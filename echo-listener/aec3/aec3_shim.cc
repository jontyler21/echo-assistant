// Tiny C shim over the distro's webrtc-audio-processing-1 (AEC3) for ctypes.
// 16 kHz mono, 10 ms frames (160 samples). Only the echo canceller (+ optional
// noise suppression and high-pass) is enabled: no AGC, so levels reach the wake word unchanged.
#include <modules/audio_processing/include/audio_processing.h>
#include <cstdint>
#include <array>
#include <cmath>
using webrtc::AudioProcessing;
using webrtc::StreamConfig;
extern "C" {
struct Shim { AudioProcessing *apm; int linear; };
// linear=1: return AEC3's linear echo canceller output (no residual suppressor, no NS):
// keeps near-end speech intact during double talk, at the cost of more residual echo.
void *aec3_new(int ns_level, int highpass, int delay_ms, int linear) {
  AudioProcessing *apm = webrtc::AudioProcessingBuilder().Create();
  if (!apm) return nullptr;
  AudioProcessing::Config c;
  c.echo_canceller.enabled = true;
  c.echo_canceller.mobile_mode = false;
  c.echo_canceller.export_linear_aec_output = linear != 0;
  c.high_pass_filter.enabled = highpass != 0;
  c.noise_suppression.enabled = ns_level > 0;
  if (ns_level > 0) {
    c.noise_suppression.level = ns_level == 1 ? AudioProcessing::Config::NoiseSuppression::kLow
                              : ns_level == 2 ? AudioProcessing::Config::NoiseSuppression::kModerate
                              : AudioProcessing::Config::NoiseSuppression::kHigh;
  }
  c.gain_controller1.enabled = false;
  c.gain_controller2.enabled = false;
  apm->ApplyConfig(c);
  apm->Initialize();
  apm->set_stream_delay_ms(delay_ms);
  return new Shim{apm, linear};
}
// mic, ref, out: 160 int16 each. Returns 0 on success.
int aec3_process(void *h, const int16_t *mic, const int16_t *ref, int16_t *out, int delay_ms) {
  Shim *sh = static_cast<Shim *>(h);
  AudioProcessing *apm = sh->apm;
  StreamConfig sc(16000, 1);
  int16_t tmp[160];
  int r = apm->ProcessReverseStream(ref, sc, sc, tmp);
  if (r) return r;
  apm->set_stream_delay_ms(delay_ms);
  r = apm->ProcessStream(mic, sc, sc, out);
  if (r || !sh->linear) return r;
  std::array<float, 160> lin[1];
  if (!apm->GetLinearAecOutput(rtc::ArrayView<std::array<float, 160>>(lin, 1))) return 0;
  for (int i = 0; i < 160; i++) {
    float v = lin[0][i];          // float in S16 range
    v = v > 32767.f ? 32767.f : (v < -32768.f ? -32768.f : v);
    out[i] = (int16_t)lrintf(v);
  }
  return 0;
}
void aec3_free(void *h) { Shim *sh = static_cast<Shim *>(h); delete sh->apm; delete sh; }
}
