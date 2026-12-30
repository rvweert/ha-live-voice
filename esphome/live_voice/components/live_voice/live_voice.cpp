#include "live_voice.h"

#ifdef USE_ESP32

#include "esphome/core/hal.h"
#include "esphome/core/log.h"

#include <algorithm>
#include <cinttypes>
#include <cstdlib>
#include <cstring>

#ifdef CONFIG_MBEDTLS_CERTIFICATE_BUNDLE
#include <esp_crt_bundle.h>
#endif

namespace esphome::live_voice {

static const char *const TAG = "live_voice";

// 16 kHz mono PCM16 is 32000 bytes per second.
static const size_t MIC_BUFFER_SIZE = 64000;       // 2 s: holds speech spoken while connecting
static const size_t SPEAKER_BUFFER_SIZE = 240000;  // 5 s at 24 kHz, the highest output rate
static const size_t TX_CHUNK = 1280;               // 40 ms per WebSocket frame

static const uint32_t CONNECT_TIMEOUT_MS = 8000;
static const uint32_t STOP_TIMEOUT_MS = 2000;
static const uint32_t DRAIN_TIMEOUT_MS = 6000;
// The server streams silence between replies. Audio above this level counts as speech.
static const int16_t AUDIBLE_LEVEL = 500;
static const uint32_t SPEAKING_HOLD_MS = 600;
// Play a short tail even if it never fills the jitter buffer.
static const uint32_t PREBUFFER_MAX_WAIT_MS = 300;

static const char *const STOP_MESSAGE = "{\"type\": \"stop\"}";
static const char *const INTERRUPT_MESSAGE = "{\"type\": \"interrupt\"}";
static const char *const STOP_WORD_MESSAGE = "{\"type\": \"interrupt\", \"hard\": true}";

// Barge-in gate. The XMOS chip removes most of the speaker from the microphone
// signal, but not all of it. While the assistant speaks, the microphone only
// goes through once the user is clearly louder than that leftover echo. The
// gate decides what the model gets to hear, not whether it was interrupted.
// The microphone delivers a chunk about every 15 ms. Levels are mean absolute
// sample values. Measured on channel 1 with a gain of 4: leftover echo averages
// 10-60 with peaks to 180, a voice at conversation distance averages 90-120
// with peaks to 250. Peaks overlap, averages do not, so the gate compares a
// short running average against a slow average of the echo.
static const uint32_t GATE_LEARN_CHUNKS = 20;    // ~300 ms to measure the echo before opening is allowed
static const uint32_t GATE_OPEN_CHUNKS = 6;      // ~90 ms above the threshold opens the gate
static const float GATE_FAST = 0.25f;            // running average of the input, ~60 ms
static const float GATE_SLOW = 0.03f;            // running average of the echo, ~500 ms
static const float GATE_INITIAL_ECHO = 40.0f;
static const float GATE_COUPLING_UP = 0.3f;      // how fast the mic/speaker echo ratio may grow
static const float GATE_COUPLING_DOWN = 0.02f;   // and shrink
static const float GATE_COUPLING_INITIAL = 0.5f; // echo per unit of playback before anything was measured
static const float GATE_COUPLING_MAX = 2.0f;
static const float GATE_COUPLING_MIN_PLAY = 200.0f;  // learn the ratio only while playback dominates the mic
static const float PLAY_LEVEL_DECAY = 0.9f;      // peak hold of the playback level per chunk handed to the speaker
static const uint32_t GATE_REPORT_CHUNKS = 70;   // log the measured levels about once a second
static const uint32_t GATE_HANGOVER_MS = 3000;   // stay open this long after a barge-in
static const uint32_t WAKE_LEVEL_HOLD_MS = 1500;  // the wake word was said within this long before start()

static float mean_level(const uint8_t *data, size_t length) {
  const auto *samples = reinterpret_cast<const int16_t *>(data);
  const size_t count = length / 2;
  if (count == 0) {
    return 0.0f;
  }
  uint32_t sum = 0;
  for (size_t i = 0; i < count; i++) {
    sum += samples[i] < 0 ? -samples[i] : samples[i];
  }
  return static_cast<float>(sum) / count;
}

void LiveVoice::setup() {
  this->mic_source_->add_data_callback([this](const std::vector<uint8_t> &data) {
    if (this->capturing_.load() && this->mic_buffer_ != nullptr) {
      this->mic_buffer_->write(data.data(), data.size());
    }
    // Peak hold of the microphone level, so start() knows how loud the wake
    // word was here compared to other satellites in the room.
    const float level = mean_level(data.data(), data.size());
    const uint32_t now = millis();
    if (level >= this->wake_level_.load() || now - this->wake_level_ms_.load() > WAKE_LEVEL_HOLD_MS) {
      this->wake_level_ = level;
      this->wake_level_ms_ = now;
    }
  });
  // Keep listening while idle, for the wake level. The wake word engine has
  // the microphone running anyway.
  this->mic_source_->start();
  xTaskCreate(LiveVoice::tx_task_, "live_voice_tx", 4096, this, 5, &this->tx_task_handle_);
}

void LiveVoice::dump_config() {
  ESP_LOGCONFIG(TAG,
                "Live Voice:\n"
                "  URL: %s\n"
                "  Mute microphone while speaking: %s\n"
                "  Jitter buffer: %" PRIu32 " ms",
                this->url_.c_str(), YESNO(this->mute_while_speaking_), this->jitter_buffer_ms_);
}

void LiveVoice::set_state_(State state) {
  this->state_ = state;
  this->state_since_ = millis();
}

void LiveVoice::start() {
  if (this->state_ != State::IDLE) {
    return;
  }
  if (this->mic_buffer_ == nullptr) {
    this->mic_buffer_ = ring_buffer::RingBuffer::create(MIC_BUFFER_SIZE);
    this->speaker_buffer_ = ring_buffer::RingBuffer::create(SPEAKER_BUFFER_SIZE);
  }
  if (this->mic_buffer_ == nullptr || this->speaker_buffer_ == nullptr) {
    ESP_LOGE(TAG, "Could not allocate audio buffers");
    this->error_trigger_.trigger();
    return;
  }
  this->mic_buffer_->reset();
  this->speaker_buffer_->reset();
  this->play_length_ = 0;
  this->play_offset_ = 0;
  this->playing_ = false;
  this->prebuffer_since_ = 0;
  this->flush_ = false;
  this->output_rate_ = 16000;
  this->text_length_ = 0;
  this->ready_ = false;
  this->ended_ = false;
  this->yielded_ = false;
  this->disconnected_ = false;
  this->server_error_ = false;
  this->tx_speaking_ = false;
  this->barge_in_ = false;
  this->last_audible_ms_ = 0;
  this->speaking_ = false;
  this->failed_ = false;

  const uint32_t wake_level = static_cast<uint32_t>(this->wake_level_.load());
  this->connect_url_ = this->url_ + (this->url_.find('?') == std::string::npos ? "?" : "&") + "level=" + std::to_string(wake_level);

  esp_websocket_client_config_t config = {};
  config.uri = this->connect_url_.c_str();
  config.headers = this->auth_header_.c_str();
  config.buffer_size = 4096;
  config.task_stack = 6144;
  config.disable_auto_reconnect = true;
  config.network_timeout_ms = 5000;
  config.ping_interval_sec = 10;
#ifdef CONFIG_MBEDTLS_CERTIFICATE_BUNDLE
  config.crt_bundle_attach = esp_crt_bundle_attach;
#endif
  this->client_ = esp_websocket_client_init(&config);
  if (this->client_ == nullptr) {
    ESP_LOGE(TAG, "Could not create WebSocket client");
    this->error_trigger_.trigger();
    return;
  }
  esp_websocket_register_events(this->client_, WEBSOCKET_EVENT_ANY, LiveVoice::ws_event_, this);
  if (esp_websocket_client_start(this->client_) != ESP_OK) {
    ESP_LOGE(TAG, "Could not start WebSocket client");
    esp_websocket_client_destroy(this->client_);
    this->client_ = nullptr;
    this->error_trigger_.trigger();
    return;
  }

  // Capture right away so nothing said during connection setup is lost.
  this->capturing_ = true;
  this->tx_idle_ = false;
  this->tx_active_ = true;
  this->set_state_(State::CONNECTING);
  ESP_LOGD(TAG, "Connecting to %s (wake level %" PRIu32 ")", this->url_.c_str(), wake_level);
  this->start_trigger_.trigger();
}

void LiveVoice::stop() {
  if (this->state_ != State::CONNECTING && this->state_ != State::STREAMING) {
    return;
  }
  ESP_LOGD(TAG, "Stop requested");
  this->capturing_ = false;
  if (esp_websocket_client_is_connected(this->client_)) {
    esp_websocket_client_send_text(this->client_, STOP_MESSAGE, strlen(STOP_MESSAGE), pdMS_TO_TICKS(200));
  }
  // The user asked for silence: drop what has not been played yet.
  this->drop_playback_();
  this->set_state_(State::STOPPING);
}

void LiveVoice::interrupt() {
  if (this->state_ != State::STREAMING) {
    return;
  }
  ESP_LOGD(TAG, "Stop word: cutting the reply");
  this->drop_playback_();
  if (esp_websocket_client_is_connected(this->client_)) {
    esp_websocket_client_send_text(this->client_, STOP_WORD_MESSAGE, strlen(STOP_WORD_MESSAGE), pdMS_TO_TICKS(200));
  }
}

void LiveVoice::begin_cleanup_() {
  this->capturing_ = false;
  this->tx_active_ = false;
  this->set_state_(State::CLEANUP);
}

void LiveVoice::loop() {
  switch (this->state_) {
    case State::IDLE:
      break;

    case State::CONNECTING:
      if (this->ready_.load()) {
        const uint32_t rate = this->output_rate_.load();
        ESP_LOGD(TAG, "Session ready after %" PRIu32 " ms, output %" PRIu32 " Hz", millis() - this->state_since_, rate);
        this->speaker_->set_audio_stream_info(audio::AudioStreamInfo(16, 1, rate));
        this->prebuffer_bytes_ = (rate * 2 * this->jitter_buffer_ms_ / 1000) & ~static_cast<size_t>(1);
        // What was captured so far is the wake word's tail and the wake sound;
        // a live model turns that into words and answers them.
        this->mic_buffer_->reset();
        this->set_state_(State::STREAMING);
        this->listening_trigger_.trigger();
      } else if (this->yielded_.load()) {
        ESP_LOGD(TAG, "Another satellite in the room took this wake word");
        this->begin_cleanup_();
      } else if (this->disconnected_.load() || this->ended_.load() ||
                 millis() - this->state_since_ > CONNECT_TIMEOUT_MS) {
        ESP_LOGW(TAG, "Could not start a session");
        this->failed_ = true;
        this->begin_cleanup_();
      }
      break;

    case State::STREAMING: {
      if (this->flush_.exchange(false)) {
        ESP_LOGD(TAG, "Interrupted: dropping queued audio");
        this->drop_playback_();
      }
      if (this->barge_in_.exchange(false)) {
        // Loud input during a reply now reaches the model. Whether it was
        // speech or a cough is the model's call: playback only stops when the
        // server says so (a flush), so keep playing for now.
        if (esp_websocket_client_is_connected(this->client_)) {
          esp_websocket_client_send_text(this->client_, INTERRUPT_MESSAGE, strlen(INTERRUPT_MESSAGE),
                                         pdMS_TO_TICKS(200));
        }
      }
      this->pump_speaker_(false);
      uint32_t last_audible = this->last_audible_ms_.load();
      bool speaking = last_audible != 0 && millis() - last_audible < SPEAKING_HOLD_MS;
      if (speaking != this->speaking_) {
        this->speaking_ = speaking;
        this->tx_speaking_ = speaking;
        if (speaking) {
          this->speaking_trigger_.trigger();
        } else {
          this->listening_trigger_.trigger();
        }
      }
      if (this->ended_.load() || this->disconnected_.load()) {
        ESP_LOGD(TAG, "Session ended by server");
        this->capturing_ = false;
        this->set_state_(State::DRAINING);
      }
      break;
    }

    case State::STOPPING:
      if (this->ended_.load() || this->disconnected_.load() || millis() - this->state_since_ > STOP_TIMEOUT_MS) {
        this->begin_cleanup_();
      }
      break;

    case State::DRAINING:
      this->pump_speaker_(true);
      if ((this->play_length_ == this->play_offset_ && this->speaker_buffer_->available() == 0) ||
          millis() - this->state_since_ > DRAIN_TIMEOUT_MS) {
        this->speaker_->finish();
        this->begin_cleanup_();
      }
      break;

    case State::CLEANUP:
      if (!this->tx_idle_.load()) {
        break;  // the sender task still holds the socket
      }
      if (this->client_ != nullptr) {
        // stop() blocks until the WebSocket task has exited; destroy() frees it.
        esp_websocket_client_stop(this->client_);
        esp_websocket_client_destroy(this->client_);
        this->client_ = nullptr;
      }
      this->set_state_(State::IDLE);
      ESP_LOGD(TAG, "Session closed");
      if (this->failed_ || this->server_error_.load()) {
        this->error_trigger_.trigger();
      }
      this->end_trigger_.trigger();
      break;
  }
}

void LiveVoice::drop_playback_() {
  this->speaker_buffer_->reset();
  this->play_length_ = 0;
  this->play_offset_ = 0;
  this->playing_ = false;
  this->prebuffer_since_ = 0;
  this->play_level_ = 0.0f;
  this->speaker_->stop();
}

void LiveVoice::pump_speaker_(bool draining) {
  if (this->play_offset_ == this->play_length_) {
    const size_t waiting = this->speaker_buffer_->available();
    if (!this->playing_ && !draining) {
      // Jitter buffer: after silence or an underrun, hold playback until a
      // cushion has built up, so late packets do not cause audible gaps.
      if (waiting == 0) {
        this->prebuffer_since_ = 0;
        return;
      }
      if (this->prebuffer_since_ == 0) {
        this->prebuffer_since_ = millis() | 1;
      }
      if (waiting < this->prebuffer_bytes_ && millis() - this->prebuffer_since_ < PREBUFFER_MAX_WAIT_MS) {
        return;
      }
      this->playing_ = true;
      this->prebuffer_since_ = 0;
    }
    this->play_length_ = this->speaker_buffer_->read(this->play_chunk_, sizeof(this->play_chunk_), 0);
    this->play_offset_ = 0;
    if (this->play_length_ > 0) {
      // Peak-hold level of what is being played, the reference for the echo gate.
      const float level = mean_level(this->play_chunk_, this->play_length_);
      this->play_level_ = std::max(level, this->play_level_.load() * PLAY_LEVEL_DECAY);
    }
    if (this->play_length_ == 0) {
      // Our queue is empty. Only a speaker that has also run dry is an underrun.
      if (this->playing_ && !this->speaker_->has_buffered_data()) {
        this->playing_ = false;
      }
      return;
    }
  }
  this->play_offset_ +=
      this->speaker_->play(this->play_chunk_ + this->play_offset_, this->play_length_ - this->play_offset_);
}

void LiveVoice::tx_task_(void *arg) {
  auto *self = static_cast<LiveVoice *>(arg);
  static uint8_t chunk[TX_CHUNK];
  // What was withheld just before the gate opened, so the first syllable of
  // an interruption is not lost.
  static uint8_t held[GATE_OPEN_CHUNKS][TX_CHUNK];
  static size_t held_length[GATE_OPEN_CHUNKS];
  uint32_t speaking_chunks = 0;
  uint32_t loud_chunks = 0;
  uint32_t open_until = 0;
  float echo_avg = GATE_INITIAL_ECHO;
  // Echo level per unit of playback level. A property of the device and the
  // room, so it is kept across replies: a reply that starts with silence (or
  // a quiet passage) gives nothing to learn from before the loud part comes.
  float coupling = GATE_COUPLING_INITIAL;
  float level_avg = 0.0f;
  float report_sum = 0.0f;
  float report_max = 0.0f;
  uint32_t report_chunks = 0;

  auto send = [self](const uint8_t *data, size_t length) {
    if (esp_websocket_client_is_connected(self->client_)) {
      esp_websocket_client_send_bin(self->client_, reinterpret_cast<const char *>(data), length, pdMS_TO_TICKS(500));
    }
  };

  while (true) {
    if (!self->tx_active_.load()) {
      self->tx_idle_ = true;
      speaking_chunks = 0;
      loud_chunks = 0;
      open_until = 0;
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }
    self->tx_idle_ = false;
    if (!self->ready_.load()) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    size_t length = self->mic_buffer_->read(chunk, sizeof(chunk), pdMS_TO_TICKS(40));
    length -= length % 2;
    if (length == 0) {
      continue;
    }

    const bool gate_open = open_until != 0 && static_cast<int32_t>(open_until - millis()) > 0;
    if (!self->tx_speaking_.load()) {
      // The assistant is silent: the microphone goes through untouched.
      speaking_chunks = 0;
      loud_chunks = 0;
      level_avg = 0.0f;
    } else if (self->half_duplex_.load()) {
      memset(chunk, 0, length);
    } else {
      // Full duplex. Report what the microphone picks up during a reply.
      const float level = mean_level(chunk, length);
      const float min_level = self->gate_min_level_.load();
      const bool gated = self->gate_enabled_.load();
      level_avg += GATE_FAST * (level - level_avg);
      // The echo scales with what the speaker plays: a loud passage in the
      // reply must not count as an interruption. Expect the larger of the
      // running echo average and the coupling-scaled playback level.
      const float play_level = self->play_level_.load();
      const float expected = std::max(echo_avg, coupling * play_level);
      const float threshold = std::max(min_level, expected * self->gate_ratio_.load());
      report_sum += level;
      report_max = std::max(report_max, level);
      if (++report_chunks >= GATE_REPORT_CHUNKS) {
        ESP_LOGD(TAG, "Mic during reply: avg %.0f max %.0f, echo avg %.0f, play %.0f x%.2f, opens above %.0f, gate %s",
                 report_sum / report_chunks, report_max, echo_avg, play_level, coupling, threshold,
                 !gated ? "off" : gate_open ? "open" : "closed");
        report_sum = 0.0f;
        report_max = 0.0f;
        report_chunks = 0;
      }
      if (gated && !gate_open) {
        speaking_chunks++;
        const bool loud = speaking_chunks > GATE_LEARN_CHUNKS && level_avg > threshold;
        if (loud) {
          memcpy(held[loud_chunks], chunk, length);
          held_length[loud_chunks] = length;
          loud_chunks++;
        } else {
          loud_chunks = 0;
          echo_avg += GATE_SLOW * (level_avg - echo_avg);
          if (play_level > GATE_COUPLING_MIN_PLAY) {
            const float ratio = std::min(level_avg / play_level, GATE_COUPLING_MAX);
            coupling += (ratio > coupling ? GATE_COUPLING_UP : GATE_COUPLING_DOWN) * (ratio - coupling);
          }
        }
        if (loud_chunks >= GATE_OPEN_CHUNKS) {
          ESP_LOGD(TAG, "Barge-in: input %.0f over echo %.0f (threshold %.0f)", level_avg, echo_avg, threshold);
          open_until = (millis() + GATE_HANGOVER_MS) | 1;
          loud_chunks = 0;
          self->barge_in_ = true;
          for (uint32_t i = 0; i + 1 < GATE_OPEN_CHUNKS; i++) {
            send(held[i], held_length[i]);
          }
          // The current chunk is the last held one; it is sent below.
        } else {
          // Keep the stream continuous, but do not let the model hear itself.
          memset(chunk, 0, length);
        }
      }
    }
    send(chunk, length);
  }
}

void LiveVoice::ws_event_(void *arg, esp_event_base_t base, int32_t event_id, void *event_data) {
  auto *self = static_cast<LiveVoice *>(arg);
  switch (event_id) {
    case WEBSOCKET_EVENT_DATA:
      self->on_ws_data_(static_cast<const esp_websocket_event_data_t *>(event_data));
      break;
    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
    case WEBSOCKET_EVENT_ERROR:
      self->disconnected_ = true;
      break;
    default:
      break;
  }
}

void LiveVoice::on_ws_data_(const esp_websocket_event_data_t *event) {
  const uint8_t opcode = event->op_code;
  if (opcode == 0x8) {  // close
    this->disconnected_ = true;
    return;
  }
  if (opcode == 0x2) {
    this->rx_binary_ = true;
  } else if (opcode == 0x1) {
    this->rx_binary_ = false;
  } else if (opcode != 0x0) {
    return;  // ping, pong
  }
  if (event->data_len <= 0) {
    return;
  }

  if (this->rx_binary_) {
    this->speaker_buffer_->write(event->data_ptr, event->data_len);
    // Look for speech so the main loop can mute the microphone and drive the LEDs.
    const auto *samples = reinterpret_cast<const int16_t *>(event->data_ptr);
    const size_t count = event->data_len / 2;
    for (size_t i = 0; i < count; i += 8) {
      if (samples[i] > AUDIBLE_LEVEL || samples[i] < -AUDIBLE_LEVEL) {
        this->last_audible_ms_ = millis() | 1;
        break;
      }
    }
    return;
  }

  // Text frames can arrive in pieces. Only the start of the message matters.
  if (event->payload_offset == 0) {
    this->text_length_ = 0;
  }
  size_t room = sizeof(this->text_) - 1 - this->text_length_;
  size_t take = std::min<size_t>(room, event->data_len);
  memcpy(this->text_ + this->text_length_, event->data_ptr, take);
  this->text_length_ += take;
  if (event->payload_offset + event->data_len >= event->payload_len) {
    this->text_[this->text_length_] = '\0';
    this->on_text_(this->text_, this->text_length_);
  }
}

static bool starts_with(const char *text, const char *prefix) { return strncmp(text, prefix, strlen(prefix)) == 0; }

void LiveVoice::on_text_(const char *text, size_t length) {
  // The server always writes "type" first; see the device protocol in the README.
  if (starts_with(text, "{\"type\": \"ready\"")) {
    static const char *const RATE_KEY = "\"output_sample_rate\": ";
    const char *rate = strstr(text, RATE_KEY);
    if (rate != nullptr) {
      const uint32_t value = strtoul(rate + strlen(RATE_KEY), nullptr, 10);
      if (value >= 8000 && value <= 48000) {
        this->output_rate_ = value;
      }
    }
    this->ready_ = true;
  } else if (starts_with(text, "{\"type\": \"flush\"")) {
    this->flush_ = true;
  } else if (starts_with(text, "{\"type\": \"end\"")) {
    if (strstr(text, "\"reason\": \"yielded\"") != nullptr) {
      this->yielded_ = true;
    }
    ESP_LOGD(TAG, "%s", text);
    this->ended_ = true;
  } else if (starts_with(text, "{\"type\": \"error\"")) {
    ESP_LOGW(TAG, "%s", text);
    this->server_error_ = true;
  } else {
    ESP_LOGV(TAG, "%s", text);
  }
}

}  // namespace esphome::live_voice

#endif  // USE_ESP32
