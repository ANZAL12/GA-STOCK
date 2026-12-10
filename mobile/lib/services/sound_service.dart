import 'package:audioplayers/audioplayers.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

class SoundService {
  static final SoundService _instance = SoundService._internal();
  factory SoundService() => _instance;
  SoundService._internal();

  AudioPool? _pool;
  AudioPlayer? _fallbackPlayer;
  AudioPool? _errorPool;
  AudioPlayer? _fallbackErrorPlayer;
  bool _initialized = false;
  Future<void>? _initFuture;
  Future<void>? _flushFuture;
  int _lastBeepMs = 0;
  int _lastErrorMs = 0;

  Future<void> init() async {
    if (_initialized) return;
    if (_initFuture != null) return _initFuture!;
    _initFuture = _performInit();
    try {
      await _initFuture;
    } finally {
      _initFuture = null;
    }
  }

  Future<void> _performInit() async {
    if (_initialized) return;
    try {
      await AudioPlayer.global.setAudioContext(AudioContext(
        android: const AudioContextAndroid(
          isSpeakerphoneOn: true,
          stayAwake: false,
          contentType: AndroidContentType.music,
          usageType: AndroidUsageType.media,
          audioFocus: AndroidAudioFocus.none,
        ),
      ));

      // 1. Initialize AudioPool with trimmed, 0-latency WAV asset
      _pool = await AudioPool.createFromAsset(
        path: 'sounds/scanner_beep.wav',
        minPlayers: 2,
        maxPlayers: 4,
        playerMode: PlayerMode.lowLatency,
      );
      debugPrint('[SoundService] AudioPool initialized with zero-latency scanner_beep.wav');
    } catch (e) {
      debugPrint('[SoundService] AudioPool init failed: $e, setting up fallback player');
    }

    // Always create pre-warmed single fallback player to prevent leak of unmanaged players
    try {
      _fallbackPlayer = AudioPlayer();
      await _fallbackPlayer!.setPlayerMode(PlayerMode.lowLatency);
      await _fallbackPlayer!.setReleaseMode(ReleaseMode.stop);
      await _fallbackPlayer!.setSource(AssetSource('sounds/scanner_beep.wav'));
    } catch (err) {
      debugPrint('[SoundService] Fallback player error: $err');
    }

    try {
      _errorPool = await AudioPool.createFromAsset(
        path: 'sounds/universfield-error-notification-129258.mp3',
        minPlayers: 1,
        maxPlayers: 3,
        playerMode: PlayerMode.lowLatency,
      );
      debugPrint('[SoundService] AudioPool initialized with error notification sound');
    } catch (e) {
      debugPrint('[SoundService] Error AudioPool init failed: $e, setting up fallback error player');
    }

    try {
      _fallbackErrorPlayer = AudioPlayer();
      await _fallbackErrorPlayer!.setPlayerMode(PlayerMode.lowLatency);
      await _fallbackErrorPlayer!.setReleaseMode(ReleaseMode.stop);
      await _fallbackErrorPlayer!.setSource(AssetSource('sounds/universfield-error-notification-129258.mp3'));
    } catch (err) {
      debugPrint('[SoundService] Fallback error player error: $err');
    }

    _initialized = true;
  }

  void playScannerBeep() {
    final now = DateTime.now().millisecondsSinceEpoch;
    // 70ms audio throttle window prevents Android native AudioTrack buffer exhaustion during burst scans
    if (now - _lastBeepMs < 70) return;
    _lastBeepMs = now;

    // 1. Immediate hardware system click (0ms response guarantee)
    try {
      SystemSound.play(SystemSoundType.click);
    } catch (_) {}

    // 2. Instant preloaded sound playback from pool or dedicated player
    try {
      if (_pool != null) {
        _pool!.start(volume: 1.0);
      } else if (_fallbackPlayer != null) {
        _fallbackPlayer!.seek(Duration.zero).then((_) {
          _fallbackPlayer!.resume();
        });
      }
    } catch (e) {
      debugPrint('[SoundService] playScannerBeep error: $e');
    }
  }

  void playErrorSound() {
    final now = DateTime.now().millisecondsSinceEpoch;
    if (now - _lastErrorMs < 70) return;
    _lastErrorMs = now;

    try {
      HapticFeedback.heavyImpact();
    } catch (_) {}

    try {
      if (_errorPool != null) {
        _errorPool!.start(volume: 1.0);
      } else if (_fallbackErrorPlayer != null) {
        _fallbackErrorPlayer!.seek(Duration.zero).then((_) {
          _fallbackErrorPlayer!.resume();
        });
      }
    } catch (e) {
      debugPrint('[SoundService] playErrorSound error: $e');
    }
  }

  /// Purges all active audio tracks, stops pending buffers, and completely resets
  /// the sound subsystem to eliminate audio delays caused by Android AudioTrack exhaustion.
  Future<void> flush() async {
    if (_flushFuture != null) return _flushFuture!;
    _flushFuture = _performFlush();
    try {
      await _flushFuture;
    } finally {
      _flushFuture = null;
    }
  }

  Future<void> _performFlush() async {
    _lastBeepMs = 0;
    _lastErrorMs = 0;

    try {
      await _pool?.dispose();
    } catch (_) {}
    _pool = null;

    try {
      await _fallbackPlayer?.stop();
      await _fallbackPlayer?.release();
      await _fallbackPlayer?.dispose();
    } catch (_) {}
    _fallbackPlayer = null;

    try {
      await _errorPool?.dispose();
    } catch (_) {}
    _errorPool = null;

    try {
      await _fallbackErrorPlayer?.stop();
      await _fallbackErrorPlayer?.release();
      await _fallbackErrorPlayer?.dispose();
    } catch (_) {}
    _fallbackErrorPlayer = null;

    _initialized = false;
    await init();
    debugPrint('[SoundService] Sound subsystem flushed and cleanly re-initialized.');
  }
}
