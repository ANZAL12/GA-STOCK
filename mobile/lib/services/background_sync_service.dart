import 'dart:async';
import 'dart:io';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'api_service.dart';
import 'offline_manager.dart';

/// Bridges the native Android [TallyBackgroundSyncService] foreground service
/// with the Flutter UI and [OfflineManager].
///
/// The native service keeps a lightweight WebSocket open to the FastAPI backend
/// and only queries PostgreSQL-backed endpoints (never TallyPrime directly).
class BackgroundSyncService {
  static final BackgroundSyncService _instance = BackgroundSyncService._internal();
  factory BackgroundSyncService() => _instance;
  BackgroundSyncService._internal();

  static const MethodChannel _channel =
      MethodChannel('com.globalagencies.godown_scanner/background_sync');

  final StreamController<String> _updateController =
      StreamController<String>.broadcast();
  bool _initialized = false;

  Stream<String> get stream => _updateController.stream;

  void init() {
    if (_initialized || !Platform.isAndroid) return;
    _initialized = true;

    _channel.setMethodCallHandler((call) async {
      if (call.method == 'onCacheUpdated') {
        final eventType = call.arguments?.toString() ?? 'updated';
        await OfflineManager().reloadFromDisk(eventType: eventType);
        ApiService().syncFromOfflineCache();
        _updateController.add(eventType);
      }
    });
  }

  Future<void> start() async {
    if (!Platform.isAndroid) return;
    init();
    try {
      await _channel.invokeMethod('startService');
    } catch (e) {
      debugPrint('[BackgroundSyncService] Failed to start service: $e');
    }
  }

  Future<void> stop() async {
    if (!Platform.isAndroid) return;
    try {
      await _channel.invokeMethod('stopService');
    } catch (e) {
      debugPrint('[BackgroundSyncService] Failed to stop service: $e');
    }
  }

  Future<bool> areNotificationsEnabled() async {
    if (!Platform.isAndroid) return true;
    try {
      final res = await _channel.invokeMethod<bool>('areNotificationsEnabled');
      return res ?? true;
    } catch (_) {
      return true;
    }
  }

  Future<bool> requestNotificationPermission() async {
    if (!Platform.isAndroid) return true;
    try {
      final res = await _channel.invokeMethod<bool>('requestNotificationPermission');
      return res ?? true;
    } catch (_) {
      return true;
    }
  }

  Future<void> openNotificationSettings() async {
    if (!Platform.isAndroid) return;
    try {
      await _channel.invokeMethod('openNotificationSettings');
    } catch (_) {}
  }

  static const String _prefBillAlertsEnabled = 'bill_alerts_enabled';

  Future<bool> getBillAlertsEnabled() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      return prefs.getBool(_prefBillAlertsEnabled) ?? true;
    } catch (_) {
      return true;
    }
  }

  Future<void> setBillAlertsEnabled(bool enabled) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool(_prefBillAlertsEnabled, enabled);
      if (enabled) {
        await requestNotificationPermission();
        await start();
      }
    } catch (_) {}
  }

  Future<bool> isIgnoringBatteryOptimizations() async {
    if (!Platform.isAndroid) return true;
    try {
      final res = await _channel.invokeMethod<bool>('isIgnoringBatteryOptimizations');
      return res ?? true;
    } catch (_) {
      return true;
    }
  }

  Future<void> requestIgnoreBatteryOptimizations() async {
    if (!Platform.isAndroid) return;
    try {
      await _channel.invokeMethod('requestIgnoreBatteryOptimizations');
    } catch (_) {}
  }
}
