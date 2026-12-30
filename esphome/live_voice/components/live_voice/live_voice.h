#pragma once

#ifdef USE_ESP32

#include "esphome/components/microphone/microphone_source.h"
#include "esphome/components/ring_buffer/ring_buffer.h"
#include "esphome/components/speaker/speaker.h"
#include "esphome/core/automation.h"
#include "esphome/core/component.h"

#include <esp_websocket_client.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <atomic>
#include <memory>
#include <string>

namespace esphome::live_voice {

enum class State : uint8_t {
  IDLE,
  CONNECTING,  // socket opening, waiting for {"type": "ready"}
  STREAMING,   // microphone up, speaker down
  STOPPING,    // stop sent, waiting for {"type": "end"}
  DRAINING,    // session over, playing out buffered audio
  CLEANUP,     // waiting for the sender task to let go of the socket
};

class LiveVoice : public Component {
 public:
  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::AFTER_CONNECTION; }

  void set_microphone_source(microphone::MicrophoneSource *source) { this->mic_source_ = source; }
  void set_speaker(speaker::Speaker *speaker) { this->speaker_ = speaker; }
  void set_url(const std::string &url) { this->url_ = url; }
  void set_token(const std::string &token) { this->auth_header_ = "Authorization: Bearer " + token + "\r\n"; }
  void set_mute_while_speaking(bool mute) {
    // Takes effect at once, also in the middle of a reply.
    this->mute_while_speaking_ = mute;
    this->half_duplex_ = mute;
  }
  void set_jitter_buffer_ms(uint32_t ms) { this->jitter_buffer_ms_ = ms; }
  /// Minimum microphone level during a reply that counts as the user talking.
  void set_barge_in_level(float level) { this->gate_min_level_ = level; }
  /// How much louder than the expected echo the microphone must be to open the gate.
  void set_barge_in_ratio(float ratio) { this->gate_ratio_ = ratio; }
  /// Hold the microphone back during replies until the user is louder than the echo.
  void set_echo_gate(bool enabled) { this->gate_enabled_ = enabled; }

  void start();
  void stop();
  /// The user said the stop word: cut the reply here and tell the server.
  void interrupt();
  bool is_running() const { return this->state_ != State::IDLE; }
  bool is_speaking() const { return this->state_ == State::STREAMING && this->speaking_; }

  Trigger<> *get_start_trigger() { return &this->start_trigger_; }
  Trigger<> *get_listening_trigger() { return &this->listening_trigger_; }
  Trigger<> *get_speaking_trigger() { return &this->speaking_trigger_; }
  Trigger<> *get_end_trigger() { return &this->end_trigger_; }
  Trigger<> *get_error_trigger() { return &this->error_trigger_; }

 protected:
  static void ws_event_(void *arg, esp_event_base_t base, int32_t event_id, void *event_data);
  static void tx_task_(void *arg);
  void on_ws_data_(const esp_websocket_event_data_t *event);
  void on_text_(const char *text, size_t length);
  void pump_speaker_(bool draining);
  void drop_playback_();
  void set_state_(State state);
  void begin_cleanup_();

  microphone::MicrophoneSource *mic_source_{nullptr};
  speaker::Speaker *speaker_{nullptr};
  std::string url_;
  std::string connect_url_;  // url_ plus how loud the wake word was
  std::string auth_header_;
  bool mute_while_speaking_{true};
  uint32_t jitter_buffer_ms_{150};

  State state_{State::IDLE};
  uint32_t state_since_{0};
  bool speaking_{false};
  bool failed_{false};

  esp_websocket_client_handle_t client_{nullptr};
  TaskHandle_t tx_task_handle_{nullptr};
  std::shared_ptr<ring_buffer::RingBuffer> mic_buffer_;
  std::shared_ptr<ring_buffer::RingBuffer> speaker_buffer_;

  // Shared with the WebSocket and sender tasks.
  std::atomic<bool> capturing_{false};
  std::atomic<bool> tx_active_{false};
  std::atomic<bool> tx_idle_{true};
  std::atomic<bool> tx_speaking_{false};  // the assistant is audible right now
  std::atomic<bool> half_duplex_{true};
  std::atomic<float> gate_min_level_{80.0f};
  std::atomic<float> gate_ratio_{2.5f};
  std::atomic<float> play_level_{0.0f};  // peak-hold level of the audio being played
  std::atomic<bool> gate_enabled_{false};
  std::atomic<bool> barge_in_{false};  // the sender task heard the user talk over the assistant
  std::atomic<bool> ready_{false};
  std::atomic<bool> ended_{false};
  std::atomic<bool> yielded_{false};  // another satellite in the room took this wake word
  std::atomic<bool> disconnected_{false};
  std::atomic<bool> server_error_{false};
  std::atomic<uint32_t> last_audible_ms_{0};
  std::atomic<bool> flush_{false};
  std::atomic<uint32_t> output_rate_{16000};
  // Loudest microphone chunk of the last WAKE_LEVEL_HOLD_MS, measured all the
  // time: at start() it says how loud the wake word was on this device.
  std::atomic<float> wake_level_{0.0f};
  std::atomic<uint32_t> wake_level_ms_{0};

  bool rx_binary_{false};
  char text_[160];
  size_t text_length_{0};

  uint8_t play_chunk_[2048];
  size_t play_length_{0};
  size_t play_offset_{0};
  // Jitter buffer: playback starts once this much audio is waiting.
  size_t prebuffer_bytes_{0};
  bool playing_{false};
  uint32_t prebuffer_since_{0};

  Trigger<> start_trigger_;
  Trigger<> listening_trigger_;
  Trigger<> speaking_trigger_;
  Trigger<> end_trigger_;
  Trigger<> error_trigger_;
};

template<typename... Ts> class StartAction final : public Action<Ts...>, public Parented<LiveVoice> {
 public:
  void play(const Ts &...x) override { this->parent_->start(); }
};

template<typename... Ts> class InterruptAction final : public Action<Ts...>, public Parented<LiveVoice> {
 public:
  void play(const Ts &...x) override { this->parent_->interrupt(); }
};

template<typename... Ts> class StopAction final : public Action<Ts...>, public Parented<LiveVoice> {
 public:
  void play(const Ts &...x) override { this->parent_->stop(); }
};

template<typename... Ts> class IsSpeakingCondition final : public Condition<Ts...>, public Parented<LiveVoice> {
 public:
  bool check(const Ts &...x) override { return this->parent_->is_speaking(); }
};

template<typename... Ts> class IsRunningCondition final : public Condition<Ts...>, public Parented<LiveVoice> {
 public:
  bool check(const Ts &...x) override { return this->parent_->is_running(); }
};

}  // namespace esphome::live_voice

#endif  // USE_ESP32
