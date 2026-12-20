//! Native Windows bidirectional PCM16 24 kHz mono streaming audio via `winmm.dll`.
//!
//! Zero external crates, zero local speech weights, zero PortAudio install:
//! - [`MicStream`]: captures 24 kHz mono 16-bit PCM in 40 ms frames for Gemini Live
//!   (`MediaKind::AudioIn`), with an independent mute toggle and live RMS level.
//! - [`SpeakerStream`]: plays 24 kHz mono 16-bit PCM from Gemini Live
//!   (`MediaKind::VoiceOut`), with instant hardware [`SpeakerStream::flush`]
//!   (`waveOutReset`) for sub-50 ms barge-in interruption.

use std::ffi::c_void;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::thread::{self, JoinHandle};
use std::time::Duration;

pub const SAMPLE_RATE: u32 = 24_000;
const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;
const WAVE_FORMAT_PCM: u16 = 1;
const WAVE_MAPPER: u32 = 0xFFFF_FFFF;
const CALLBACK_NULL: u32 = 0;
const WHDR_DONE: u32 = 0x0000_0001;
const MMSYSERR_NOERROR: u32 = 0;
/// 40 ms at 24 kHz mono PCM16 = 960 samples = 1920 bytes.
const MIC_CHUNK_BYTES: usize = 1920;
const MIC_BUFFERS: usize = 8;

#[repr(C)]
#[derive(Clone, Copy)]
struct WaveFormatEx {
    w_format_tag: u16,
    n_channels: u16,
    n_samples_per_sec: u32,
    n_avg_bytes_per_sec: u32,
    n_block_align: u16,
    w_bits_per_sample: u16,
    cb_size: u16,
}

#[repr(C)]
struct WaveHdr {
    lp_data: *mut u8,
    dw_buffer_length: u32,
    dw_bytes_recorded: u32,
    dw_user: usize,
    dw_flags: u32,
    dw_loops: u32,
    lp_next: *mut WaveHdr,
    reserved: usize,
}

#[link(name = "winmm")]
unsafe extern "system" {
    fn waveInGetNumDevs() -> u32;
    fn waveOutGetNumDevs() -> u32;
    fn waveInOpen(
        phwi: *mut *mut c_void,
        u_device_id: u32,
        pwfx: *const WaveFormatEx,
        dw_callback: usize,
        dw_instance: usize,
        fdw_open: u32,
    ) -> u32;
    fn waveInPrepareHeader(hwi: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
    fn waveInUnprepareHeader(hwi: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
    fn waveInAddBuffer(hwi: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
    fn waveInStart(hwi: *mut c_void) -> u32;
    fn waveInStop(hwi: *mut c_void) -> u32;
    fn waveInReset(hwi: *mut c_void) -> u32;
    fn waveInClose(hwi: *mut c_void) -> u32;

    fn waveOutOpen(
        phwo: *mut *mut c_void,
        u_device_id: u32,
        pwfx: *const WaveFormatEx,
        dw_callback: usize,
        dw_instance: usize,
        fdw_open: u32,
    ) -> u32;
    fn waveOutPrepareHeader(hwo: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
    fn waveOutUnprepareHeader(hwo: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
    fn waveOutWrite(hwo: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
    fn waveOutReset(hwo: *mut c_void) -> u32;
    fn waveOutClose(hwo: *mut c_void) -> u32;
}

fn pcm_format() -> WaveFormatEx {
    let block_align = CHANNELS * (BITS_PER_SAMPLE / 8);
    WaveFormatEx {
        w_format_tag: WAVE_FORMAT_PCM,
        n_channels: CHANNELS,
        n_samples_per_sec: SAMPLE_RATE,
        n_avg_bytes_per_sec: SAMPLE_RATE * block_align as u32,
        n_block_align: block_align,
        w_bits_per_sample: BITS_PER_SAMPLE,
        cb_size: 0,
    }
}

/// Summary of available Windows audio capture/playback devices.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AudioDevices {
    pub input_count: u32,
    pub output_count: u32,
}

pub fn audio_devices() -> AudioDevices {
    // SAFETY: plain device-count queries in winmm.
    unsafe {
        AudioDevices {
            input_count: waveInGetNumDevs(),
            output_count: waveOutGetNumDevs(),
        }
    }
}

/// Compute normalized RMS amplitude (0.0..=1.0) of little-endian PCM16 samples.
pub fn pcm16_rms(pcm: &[u8]) -> f32 {
    let n = pcm.len() / 2;
    if n == 0 {
        return 0.0;
    }
    let mut sum = 0.0f64;
    for chunk in pcm.chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]) as f64 / 32768.0;
        sum += s * s;
    }
    (sum / n as f64).sqrt().clamp(0.0, 1.0) as f32
}

/// Live microphone capture stream (24 kHz mono PCM16).
pub struct MicStream {
    stop: Arc<AtomicBool>,
    muted: Arc<AtomicBool>,
    level: Arc<AtomicU32>,
    rx: Receiver<Vec<u8>>,
    thread: Option<JoinHandle<()>>,
}

impl MicStream {
    pub fn start() -> Result<Self, String> {
        let devs = audio_devices();
        if devs.input_count == 0 {
            return Err("No Windows microphone input device found.".into());
        }
        let stop = Arc::new(AtomicBool::new(false));
        let muted = Arc::new(AtomicBool::new(false));
        let level = Arc::new(AtomicU32::new(0));
        let (tx, rx) = mpsc::channel::<Vec<u8>>();
        let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();

        let stop_c = stop.clone();
        let muted_c = muted.clone();
        let level_c = level.clone();

        let thread = thread::Builder::new()
            .name("simmy-mic".into())
            .spawn(move || {
                let fmt = pcm_format();
                let mut hwi: *mut c_void = std::ptr::null_mut();
                // SAFETY: valid format pointer; CALLBACK_NULL uses polled WHDR_DONE.
                let rc = unsafe { waveInOpen(&mut hwi, WAVE_MAPPER, &fmt, 0, 0, CALLBACK_NULL) };
                if rc != MMSYSERR_NOERROR || hwi.is_null() {
                    let _ = ready_tx.send(Err(format!(
                        "Could not open Windows microphone (winmm error {rc}). Check Windows Privacy > Microphone."
                    )));
                    return;
                }

                let mut bufs: Vec<Box<[u8; MIC_CHUNK_BYTES]>> =
                    (0..MIC_BUFFERS).map(|_| Box::new([0u8; MIC_CHUNK_BYTES])).collect();
                let mut hdrs: Vec<Box<WaveHdr>> = bufs
                    .iter_mut()
                    .map(|b| {
                        Box::new(WaveHdr {
                            lp_data: b.as_mut_ptr(),
                            dw_buffer_length: MIC_CHUNK_BYTES as u32,
                            dw_bytes_recorded: 0,
                            dw_user: 0,
                            dw_flags: 0,
                            dw_loops: 0,
                            lp_next: std::ptr::null_mut(),
                            reserved: 0,
                        })
                    })
                    .collect();

                let hdr_size = size_of::<WaveHdr>() as u32;
                unsafe {
                    for h in &mut hdrs {
                        let _ = waveInPrepareHeader(hwi, h.as_mut(), hdr_size);
                        let _ = waveInAddBuffer(hwi, h.as_mut(), hdr_size);
                    }
                    let rc = waveInStart(hwi);
                    if rc != MMSYSERR_NOERROR {
                        let _ = waveInReset(hwi);
                        for h in &mut hdrs {
                            let _ = waveInUnprepareHeader(hwi, h.as_mut(), hdr_size);
                        }
                        let _ = waveInClose(hwi);
                        let _ = ready_tx.send(Err(format!("Could not start microphone capture (winmm error {rc}).")));
                        return;
                    }
                }
                let _ = ready_tx.send(Ok(()));

                while !stop_c.load(Ordering::Relaxed) {
                    let mut any = false;
                    for (idx, h) in hdrs.iter_mut().enumerate() {
                        // SAFETY: polling WHDR_DONE on our own prepared buffers.
                        let flags = unsafe { std::ptr::read_volatile(&h.dw_flags) };
                        if flags & WHDR_DONE != 0 {
                            any = true;
                            let rec = (h.dw_bytes_recorded as usize).min(MIC_CHUNK_BYTES);
                            if rec >= 2 && !muted_c.load(Ordering::Relaxed) {
                                let slice = &bufs[idx][..rec - (rec % 2)];
                                let rms = pcm16_rms(slice);
                                level_c.store(rms.to_bits(), Ordering::Relaxed);
                                let _ = tx.send(slice.to_vec());
                            } else {
                                level_c.store(0, Ordering::Relaxed);
                            }
                            h.dw_bytes_recorded = 0;
                            h.dw_flags &= !WHDR_DONE;
                            unsafe {
                                let _ = waveInAddBuffer(hwi, h.as_mut(), hdr_size);
                            }
                        }
                    }
                    if !any {
                        thread::sleep(Duration::from_millis(8));
                    }
                }

                // SAFETY: stop/reset before unpreparing and dropping buffers.
                unsafe {
                    let _ = waveInStop(hwi);
                    let _ = waveInReset(hwi);
                    for h in &mut hdrs {
                        let _ = waveInUnprepareHeader(hwi, h.as_mut(), hdr_size);
                    }
                    let _ = waveInClose(hwi);
                }
                level_c.store(0, Ordering::Relaxed);
            })
            .map_err(|e| format!("mic thread: {e}"))?;

        ready_rx
            .recv_timeout(Duration::from_secs(3))
            .map_err(|_| "Timed out opening Windows microphone".to_string())??;

        Ok(Self {
            stop,
            muted,
            level,
            rx,
            thread: Some(thread),
        })
    }

    pub fn set_muted(&self, muted: bool) {
        self.muted.store(muted, Ordering::Relaxed);
        if muted {
            self.level.store(0, Ordering::Relaxed);
        }
    }

    pub fn is_muted(&self) -> bool {
        self.muted.load(Ordering::Relaxed)
    }

    /// Live RMS level in `0.0..=1.0` for UI waveform rendering.
    pub fn level(&self) -> f32 {
        f32::from_bits(self.level.load(Ordering::Relaxed))
    }

    /// Drain all recorded 24 kHz mono PCM16 chunks without blocking.
    pub fn drain(&self) -> Vec<Vec<u8>> {
        self.rx.try_iter().collect()
    }
}

impl Drop for MicStream {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

enum SpeakerCmd {
    Play(Vec<u8>),
    Flush,
    Stop,
}

/// Live speaker output stream (24 kHz mono PCM16) with instant barge-in flush.
pub struct SpeakerStream {
    tx: Sender<SpeakerCmd>,
    speaking: Arc<AtomicBool>,
    level: Arc<AtomicU32>,
    thread: Option<JoinHandle<()>>,
}

struct ActiveOutBuf {
    _data: Box<[u8]>,
    hdr: Box<WaveHdr>,
    rms: f32,
}

impl SpeakerStream {
    pub fn start() -> Result<Self, String> {
        let devs = audio_devices();
        if devs.output_count == 0 {
            return Err("No Windows audio playback device found.".into());
        }
        let (tx, rx) = mpsc::channel::<SpeakerCmd>();
        let speaking = Arc::new(AtomicBool::new(false));
        let speaking_c = speaking.clone();
        let level = Arc::new(AtomicU32::new(0));
        let level_c = level.clone();
        let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();

        let thread = thread::Builder::new()
            .name("simmy-speaker".into())
            .spawn(move || {
                let fmt = pcm_format();
                let mut hwo: *mut c_void = std::ptr::null_mut();
                // SAFETY: valid format pointer; CALLBACK_NULL uses polled WHDR_DONE.
                let rc = unsafe { waveOutOpen(&mut hwo, WAVE_MAPPER, &fmt, 0, 0, CALLBACK_NULL) };
                if rc != MMSYSERR_NOERROR || hwo.is_null() {
                    let _ = ready_tx.send(Err(format!("Could not open Windows audio output (winmm error {rc}).")));
                    return;
                }
                let _ = ready_tx.send(Ok(()));

                let hdr_size = size_of::<WaveHdr>() as u32;
                let mut active: Vec<ActiveOutBuf> = Vec::new();
                let mut smoothed_level = 0.0f32;

                let reclaim = |hwo: *mut c_void, active: &mut Vec<ActiveOutBuf>| {
                    active.retain_mut(|b| {
                        let done = unsafe { std::ptr::read_volatile(&b.hdr.dw_flags) } & WHDR_DONE != 0;
                        if done {
                            unsafe {
                                let _ = waveOutUnprepareHeader(hwo, b.hdr.as_mut(), hdr_size);
                            }
                            false
                        } else {
                            true
                        }
                    });
                };

                loop {
                    reclaim(hwo, &mut active);
                    if active.is_empty() {
                        speaking_c.store(false, Ordering::Relaxed);
                        smoothed_level = 0.0;
                        level_c.store(0.0f32.to_bits(), Ordering::Relaxed);
                    } else {
                        speaking_c.store(true, Ordering::Relaxed);
                        let active_max = active.iter().map(|b| b.rms).fold(0.0f32, f32::max);
                        smoothed_level = active_max.max(smoothed_level * 0.85).clamp(0.0, 1.0);
                        level_c.store(smoothed_level.to_bits(), Ordering::Relaxed);
                    }
                    match rx.recv_timeout(Duration::from_millis(12)) {
                        Ok(SpeakerCmd::Play(pcm)) if pcm.len() >= 2 => {
                            let len = pcm.len() - (pcm.len() % 2);
                            let rms = pcm16_rms(&pcm[..len]);
                            let mut data = pcm[..len].to_vec().into_boxed_slice();
                            let mut hdr = Box::new(WaveHdr {
                                lp_data: data.as_mut_ptr(),
                                dw_buffer_length: len as u32,
                                dw_bytes_recorded: 0,
                                dw_user: 0,
                                dw_flags: 0,
                                dw_loops: 0,
                                lp_next: std::ptr::null_mut(),
                                reserved: 0,
                            });
                            unsafe {
                                if waveOutPrepareHeader(hwo, hdr.as_mut(), hdr_size) == MMSYSERR_NOERROR {
                                    let _ = waveOutWrite(hwo, hdr.as_mut(), hdr_size);
                                    active.push(ActiveOutBuf {
                                        _data: data,
                                        hdr,
                                        rms,
                                    });
                                    speaking_c.store(true, Ordering::Relaxed);
                                    let active_max = active.iter().map(|b| b.rms).fold(rms, f32::max);
                                    smoothed_level = active_max.max(smoothed_level * 0.85).clamp(0.0, 1.0);
                                    level_c.store(smoothed_level.to_bits(), Ordering::Relaxed);
                                }
                            }
                        }
                        Ok(SpeakerCmd::Play(_)) => {}
                        Ok(SpeakerCmd::Flush) => {
                            // Instant hardware stop & drain queued audio for barge-in.
                            unsafe {
                                let _ = waveOutReset(hwo);
                            }
                            for mut b in active.drain(..) {
                                unsafe {
                                    let _ = waveOutUnprepareHeader(hwo, b.hdr.as_mut(), hdr_size);
                                }
                            }
                            // Drop any already-queued Play commands ahead of Flush.
                            while let Ok(cmd) = rx.try_recv() {
                                if matches!(cmd, SpeakerCmd::Stop) {
                                    unsafe {
                                        let _ = waveOutClose(hwo);
                                    }
                                    speaking_c.store(false, Ordering::Relaxed);
                                    level_c.store(0.0f32.to_bits(), Ordering::Relaxed);
                                    return;
                                }
                            }
                            smoothed_level = 0.0;
                            speaking_c.store(false, Ordering::Relaxed);
                            level_c.store(0.0f32.to_bits(), Ordering::Relaxed);
                        }
                        Ok(SpeakerCmd::Stop) | Err(mpsc::RecvTimeoutError::Disconnected) => break,
                        Err(mpsc::RecvTimeoutError::Timeout) => {}
                    }
                }

                unsafe {
                    let _ = waveOutReset(hwo);
                    for mut b in active.drain(..) {
                        let _ = waveOutUnprepareHeader(hwo, b.hdr.as_mut(), hdr_size);
                    }
                    let _ = waveOutClose(hwo);
                }
                speaking_c.store(false, Ordering::Relaxed);
                level_c.store(0.0f32.to_bits(), Ordering::Relaxed);
            })
            .map_err(|e| format!("speaker thread: {e}"))?;

        ready_rx
            .recv_timeout(Duration::from_secs(3))
            .map_err(|_| "Timed out opening Windows audio output".to_string())??;

        Ok(Self {
            tx,
            speaking,
            level,
            thread: Some(thread),
        })
    }

    pub fn play(&self, pcm_24k: &[u8]) {
        if !pcm_24k.is_empty() {
            let _ = self.tx.send(SpeakerCmd::Play(pcm_24k.to_vec()));
        }
    }

    /// Immediately cut off any in-flight spoken audio (barge-in / Stop).
    pub fn flush(&self) {
        self.level.store(0.0f32.to_bits(), Ordering::Relaxed);
        let _ = self.tx.send(SpeakerCmd::Flush);
    }

    pub fn is_speaking(&self) -> bool {
        self.speaking.load(Ordering::Relaxed)
    }

    /// Real-time smoothed RMS output level in `0.0..=1.0` for adaptive echo gating.
    pub fn output_level(&self) -> f32 {
        f32::from_bits(self.level.load(Ordering::Relaxed)).clamp(0.0, 1.0)
    }
}

impl Drop for SpeakerStream {
    fn drop(&mut self) {
        let _ = self.tx.send(SpeakerCmd::Stop);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pcm16_rms_silence_vs_loud_waveforms() {
        assert_eq!(pcm16_rms(&[]), 0.0);
        assert_eq!(pcm16_rms(&[0x7f]), 0.0);

        let silence = vec![0u8; 960 * 2];
        assert_eq!(pcm16_rms(&silence), 0.0);

        // Square wave at +/-16384 => exact normalized RMS of 0.5.
        let mut square = Vec::with_capacity(960 * 2);
        for i in 0..960 {
            let sample: i16 = if i % 2 == 0 { 16_384 } else { -16_384 };
            square.extend_from_slice(&sample.to_le_bytes());
        }
        let sq_rms = pcm16_rms(&square);
        assert!((sq_rms - 0.5).abs() < 1e-4, "expected ~0.5 square RMS, got {sq_rms}");

        // Loud 500 Hz sine wave (20 exact cycles in 40 ms @ 24 kHz, peak 0.8 => RMS ~0.5657).
        let mut sine = Vec::with_capacity(960 * 2);
        let peak = 0.8 * 32_767.0;
        for i in 0..960 {
            let t = i as f64 / SAMPLE_RATE as f64;
            let sample = (peak * (2.0 * std::f64::consts::PI * 500.0 * t).sin()).round() as i16;
            sine.extend_from_slice(&sample.to_le_bytes());
        }
        let sine_rms = pcm16_rms(&sine);
        assert!(
            (sine_rms - 0.5657).abs() < 0.01,
            "expected ~0.5657 sine RMS, got {sine_rms}"
        );
        assert!(sine_rms > sq_rms);
    }
}
