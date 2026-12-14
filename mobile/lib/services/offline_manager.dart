import 'dart:async';
import 'dart:convert';
import 'package:flutter/foundation.dart' hide Category;
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import '../models/models.dart';
import 'api_service.dart';
import 'offline_queue_service.dart';
import 'websocket_service.dart';

Map<String, Map<String, dynamic>> _decodeSerialsMapIsolate(String raw) {
  final decoded = jsonDecode(raw);
  final out = <String, Map<String, dynamic>>{};
  if (decoded is Map) {
    decoded.forEach((k, v) {
      if (v is Map) {
        out[k.toString().toUpperCase()] = Map<String, dynamic>.from(v);
      }
    });
  }
  return out;
}

List<Map<String, dynamic>> _decodeJsonListIsolate(String raw) {
  final decoded = jsonDecode(raw);
  if (decoded is List) {
    return decoded
        .whereType<Map>()
        .map((e) => Map<String, dynamic>.from(e))
        .toList();
  }
  return const [];
}

Map<String, dynamic> _decodeSnapshotResponseIsolate(String raw) {
  final decoded = jsonDecode(raw);
  if (decoded is! Map) return <String, dynamic>{};
  final result = Map<String, dynamic>.from(decoded);
  final rawSerials = result['serials'];
  if (rawSerials is Map) {
    final upper = <String, Map<String, dynamic>>{};
    rawSerials.forEach((k, v) {
      if (v is Map) {
        upper[k.toString().toUpperCase()] = Map<String, dynamic>.from(v);
      }
    });
    result['serials'] = upper;
  }
  return result;
}

String _encodeJsonIsolate(Object? value) => jsonEncode(value);

class OfflineManager {
  static final OfflineManager _instance = OfflineManager._internal();
  factory OfflineManager() => _instance;
  OfflineManager._internal();

  final ValueNotifier<bool> isOnlineNotifier = ValueNotifier<bool>(true);
  final ValueNotifier<bool> isSyncingNotifier = ValueNotifier<bool>(false);
  final ValueNotifier<int> pendingDispatchCountNotifier = ValueNotifier<int>(0);
  final ValueNotifier<String?> syncStatusNotifier = ValueNotifier<String?>(null);
  final ValueNotifier<bool> showOfflineWarningNotifier = ValueNotifier<bool>(false);

  // In-memory fast cache
  final Map<String, Map<String, dynamic>> _serials = {};
  List<Product> _products = [];
  List<Category> _categories = [];
  List<Shop> _shops = [];
  List<TallySalesVoucher> _tallyVouchers = [];
  final Set<String> _locallyProcessedTallyKeys = {};
  List<Map<String, dynamic>> _queuedDispatches = [];

  StreamSubscription? _wsSubscription;
  Timer? _healthCheckTimer;
  Timer? _offlineWarningTimer;
  DateTime? _disconnectedSince;
  DateTime? _lastDispatchSyncAttemptAt;
  int _consecutiveFailures = 0;
  bool _isInitialized = false;
  bool _isSyncing = false;
  Future<void>? _reloadInFlight;
  bool _pendingFullReload = false;
  bool _pendingVouchersReload = false;
  Timer? _serialsSaveTimer;
  Timer? _wsSyncDebounceTimer;
  DateTime? _lastWsSnapshotSyncAt;

  Map<String, Map<String, dynamic>> get serials => _serials;
  List<Product> get products => _products;
  List<Category> get categories => _categories;
  List<Shop> get shops => _shops;
  List<TallySalesVoucher> get tallyVouchers {
    return _tallyVouchers.where((v) {
      if (v.isProcessed || v.isCancelled || v.isDeleted) return false;
      if (isLocallyProcessedVoucher(v)) return false;
      return v.isWithinLastDays(10);
    }).toList();
  }
  int get pendingDispatchCount => _queuedDispatches.length;

  bool isLocallyProcessedVoucher(TallySalesVoucher v) {
    final idKey = v.id.trim().toLowerCase();
    final numKey = v.voucherNumber.trim().toLowerCase();
    return (idKey.isNotEmpty && _locallyProcessedTallyKeys.contains(idKey)) ||
        (numKey.isNotEmpty && _locallyProcessedTallyKeys.contains(numKey));
  }

  TallySalesVoucher? getTallyVoucherById(String id) {
    final target = id.trim().toLowerCase();
    for (final v in _tallyVouchers) {
      if (v.id.trim().toLowerCase() == target) return v;
    }
    return null;
  }
  Product? getProductById(String id) {
    try {
      return _products.firstWhere((p) => p.id.toLowerCase() == id.toLowerCase());
    } catch (_) {
      return null;
    }
  }

  Category? getCategoryById(String id) {
    try {
      return _categories.firstWhere((c) => c.id.toLowerCase() == id.toLowerCase());
    } catch (_) {
      return null;
    }
  }

  Shop? getShopById(String id) {
    try {
      return _shops.firstWhere((s) => s.id.toLowerCase() == id.toLowerCase());
    } catch (_) {
      return null;
    }
  }

  bool get isOnline => isOnlineNotifier.value;

  void markOffline() {
    // Never mark offline if WebSocket is actively connected and alive
    if (WebSocketService().isConnected) return;
    _consecutiveFailures++;
    if (_consecutiveFailures >= 3) {
      _setOnlineStatus(false);
    }
  }

  void markOnline() {
    _consecutiveFailures = 0;
    _setOnlineStatus(true);
  }

  void setOffline(bool offline) {
    _setOnlineStatus(!offline);
  }

  Future<void> init() async {
    if (_isInitialized) return;
    _isInitialized = true;

    await _loadFromDisk();
    _startHealthChecks();
    _listenToWebSocket();

    // Check server health immediately so offline status is accurate right at startup
    await checkServerHealth(timeoutSeconds: 3);

    if (isOnlineNotifier.value) {
      unawaited(syncFromBackend(silent: true));
      if (_queuedDispatches.isNotEmpty) {
        unawaited(syncPendingDispatches());
      }
    }
  }

  static bool _isVoucherOnlyEvent(String? eventType) {
    switch (eventType) {
      case 'vouchers_synced':
      case 'tally_bill_created':
      case 'tally_bill_processed':
      case 'tally_bill_cancelled':
      case 'bill_cancelled':
        return true;
      default:
        return false;
    }
  }

  /// Reloads SharedPreferences from disk after background native service writes.
  /// Coalesces overlapping triggers and scopes voucher-only updates so huge
  /// serials/product caches are not re-decoded unnecessarily on the UI thread.
  Future<void> reloadFromDisk({String? eventType}) async {
    if (_isVoucherOnlyEvent(eventType)) {
      _pendingVouchersReload = true;
    } else {
      _pendingFullReload = true;
    }

    if (_reloadInFlight != null) {
      await _reloadInFlight;
      return;
    }

    final completer = Completer<void>();
    _reloadInFlight = completer.future;
    try {
      while (_pendingFullReload || _pendingVouchersReload) {
        final doFull = _pendingFullReload;
        _pendingFullReload = false;
        _pendingVouchersReload = false;
        final prefs = await SharedPreferences.getInstance();
        await prefs.reload();
        await _loadFromDisk(vouchersOnly: !doFull);
      }
    } catch (e) {
      debugPrint('[OfflineManager] reloadFromDisk failed: $e');
    } finally {
      _reloadInFlight = null;
      completer.complete();
    }
  }

  Future<void> _loadFromDisk({bool vouchersOnly = false}) async {
    try {
      final prefs = await SharedPreferences.getInstance();

      if (!vouchersOnly) {
        // 1. Products
        final pJson = prefs.getString('cache_products_json');
        if (pJson != null) {
          try {
            final list = pJson.length > 16384
                ? await compute(_decodeJsonListIsolate, pJson)
                : _decodeJsonListIsolate(pJson);
            _products = list.map((p) => Product.fromJson(p)).toList();
          } catch (_) {}
        }

        // 2. Categories
        final cJson = prefs.getString('cache_categories_json');
        if (cJson != null) {
          try {
            final list = cJson.length > 16384
                ? await compute(_decodeJsonListIsolate, cJson)
                : _decodeJsonListIsolate(cJson);
            _categories = list.map((c) => Category.fromJson(c)).toList();
          } catch (_) {}
        }

        // 3. Shops
        final sJson = prefs.getString('cache_shops_json');
        if (sJson != null) {
          try {
            final list = sJson.length > 16384
                ? await compute(_decodeJsonListIsolate, sJson)
                : _decodeJsonListIsolate(sJson);
            _shops = list.map((s) => Shop.fromJson(s)).toList();
          } catch (_) {}
        }

        // 4. Serials snapshot (heaviest payload: offload to background isolate when >16KB)
        final snJson = prefs.getString('cache_serials_snapshot_json');
        if (snJson != null) {
          try {
            final decoded = snJson.length > 16384
                ? await compute(_decodeSerialsMapIsolate, snJson)
                : _decodeSerialsMapIsolate(snJson);
            _serials
              ..clear()
              ..addAll(decoded);
          } catch (_) {}
        }

        // 5. Queued dispatches
        final qJson = prefs.getString('offline_dispatch_queue_json');
        if (qJson != null) {
          try {
            final list = qJson.length > 16384
                ? await compute(_decodeJsonListIsolate, qJson)
                : _decodeJsonListIsolate(qJson);
            _queuedDispatches = list;
            pendingDispatchCountNotifier.value = _queuedDispatches.length;
          } catch (_) {}
        }
      }

      // 6. Locally processed Tally keys (from offline dispatches awaiting sync)
      final tpJson = prefs.getString('cache_tally_processed_keys_json');
      if (tpJson != null) {
        try {
          final List list = jsonDecode(tpJson);
          _locallyProcessedTallyKeys
            ..clear()
            ..addAll(list.map((e) => e.toString().trim().toLowerCase()).where((e) => e.isNotEmpty));
        } catch (_) {}
      }

      // 7. Cached Tally sales vouchers (last 10 days)
      final tvJson = prefs.getString('cache_tally_vouchers_json');
      if (tvJson != null) {
        try {
          final list = tvJson.length > 16384
              ? await compute(_decodeJsonListIsolate, tvJson)
              : _decodeJsonListIsolate(tvJson);
          _tallyVouchers = list
              .map((e) => TallySalesVoucher.fromJson(e))
              .where((v) => v.isWithinLastDays(10))
              .toList();
        } catch (_) {}
      }

      debugPrint('[OfflineManager] Loaded ${_serials.length} cached serials, ${_products.length} products, ${_categories.length} categories, ${_shops.length} shops, ${_tallyVouchers.length} tally bills (vouchersOnly=$vouchersOnly)');
    } catch (e) {
      debugPrint('[OfflineManager] Error loading offline cache: $e');
    }
  }

  Future<void> _saveToDisk({bool immediate = false}) async {
    if (!immediate) {
      _serialsSaveTimer?.cancel();
      _serialsSaveTimer = Timer(const Duration(milliseconds: 600), () {
        unawaited(_writeSerialsAndQueueToDisk());
      });
      return;
    }
    _serialsSaveTimer?.cancel();
    _serialsSaveTimer = null;
    await _writeSerialsAndQueueToDisk();
  }

  Future<void> _writeSerialsAndQueueToDisk() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final serialsCopy = Map<String, Map<String, dynamic>>.from(_serials);
      final encodedSerials = serialsCopy.length > 100
          ? await compute(_encodeJsonIsolate, serialsCopy)
          : jsonEncode(serialsCopy);
      await prefs.setString('cache_serials_snapshot_json', encodedSerials);
      await prefs.setString('offline_dispatch_queue_json', jsonEncode(_queuedDispatches));
    } catch (_) {}
  }

  void _startHealthChecks() {
    _healthCheckTimer?.cancel();
    _healthCheckTimer = Timer.periodic(const Duration(seconds: 15), (_) async {
      await checkServerHealth(timeoutSeconds: 6);
    });
  }

  Future<bool> checkServerHealth({int timeoutSeconds = 6}) async {
    // If WebSocket is actively connected, the server is definitively reachable
    if (WebSocketService().isConnected) {
      _consecutiveFailures = 0;
      _setOnlineStatus(true);
      return true;
    }

    final api = ApiService();
    try {
      final baseUri = Uri.parse(api.baseUrl);
      final healthUri = baseUri.replace(path: '/health', queryParameters: null);

      final res = await http.get(healthUri).timeout(Duration(seconds: timeoutSeconds));
      final bool online = (res.statusCode == 200);
      if (online) {
        _consecutiveFailures = 0;
        _setOnlineStatus(true);
      } else {
        _consecutiveFailures++;
        if (_consecutiveFailures >= 3) {
          _setOnlineStatus(false);
        }
      }
      return online;
    } catch (_) {
      // Re-verify if WebSocket connected in the meantime
      if (WebSocketService().isConnected) {
        _consecutiveFailures = 0;
        _setOnlineStatus(true);
        return true;
      }
      _consecutiveFailures++;
      if (_consecutiveFailures >= 3) {
        _setOnlineStatus(false);
      }
      return false;
    }
  }

  void _setOnlineStatus(bool online, {bool triggerQueueSync = true}) {
    if (online) {
      _consecutiveFailures = 0;
      _disconnectedSince = null;
      _offlineWarningTimer?.cancel();
      _offlineWarningTimer = null;
      showOfflineWarningNotifier.value = false;

      if (!isOnlineNotifier.value) {
        isOnlineNotifier.value = true;
        syncStatusNotifier.value = 'Connected';
        // Auto-sync snapshot and queued dispatches silently on reconnect
        unawaited(syncFromBackend(silent: true));
        if (triggerQueueSync) {
          unawaited(syncPendingDispatches(force: true));
        }
      } else if (triggerQueueSync) {
        // Automatically sync whenever pending queue items exist (rate-limited by cooldown)
        unawaited(OfflineQueueService().totalPendingCount().then((count) {
          if (count > 0 || _queuedDispatches.isNotEmpty) {
            unawaited(syncPendingDispatches());
          }
        }));
      }
    } else {
      if (isOnlineNotifier.value) {
        isOnlineNotifier.value = false;
        syncStatusNotifier.value = 'Server not reachable • Offline mode';
      }
      _disconnectedSince ??= DateTime.now();
      _offlineWarningTimer ??= Timer(const Duration(minutes: 1), () {
        if (!isOnlineNotifier.value) {
          showOfflineWarningNotifier.value = true;
        }
      });
    }
  }

  void updateShop(Shop shop) {
    final idx = _shops.indexWhere((s) => s.id == shop.id);
    if (!shop.isActive) {
      if (idx != -1) _shops.removeAt(idx);
    } else {
      if (idx != -1) {
        _shops[idx] = shop;
      } else {
        _shops.add(shop);
      }
      _shops.sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));
    }
    ApiService().updateCachedShop(shop);
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_shops_json', jsonEncode(_shops.map((s) => s.toJson()).toList()));
    }).catchError((_) {});
  }

  void removeShop(String id) {
    _shops.removeWhere((s) => s.id == id);
    ApiService().removeCachedShop(id);
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_shops_json', jsonEncode(_shops.map((s) => s.toJson()).toList()));
    }).catchError((_) {});
  }

  void updateProduct(Product product) {
    final idx = _products.indexWhere((p) => p.id == product.id);
    if (idx != -1) {
      _products[idx] = product;
    } else {
      _products.insert(0, product);
    }
    ApiService().updateCachedProduct(product);
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_products_json', jsonEncode(_products.map((p) => p.toJson()).toList()));
    }).catchError((_) {});
  }

  void removeProduct(String id) {
    _products.removeWhere((p) => p.id == id);
    if (ApiService().cachedProducts != null) {
      ApiService().cachedProducts!.removeWhere((p) => p.id == id);
    }
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_products_json', jsonEncode(_products.map((p) => p.toJson()).toList()));
    }).catchError((_) {});
  }

  void updateCategory(Category category) {
    final idx = _categories.indexWhere((c) => c.id == category.id);
    if (!category.isActive) {
      if (idx != -1) _categories.removeAt(idx);
    } else {
      if (idx != -1) {
        _categories[idx] = category;
      } else {
        _categories.add(category);
      }
      _categories.sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));
    }
    ApiService().updateCachedCategory(category);
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_categories_json', jsonEncode(_categories.map((c) => c.toJson()).toList()));
    }).catchError((_) {});
  }

  void removeCategory(String id) {
    _categories.removeWhere((c) => c.id == id);
    ApiService().removeCachedCategory(id);
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_categories_json', jsonEncode(_categories.map((c) => c.toJson()).toList()));
    }).catchError((_) {});
  }

  Future<void> saveTallyVouchers(List<TallySalesVoucher> vouchers) async {
    final serverIds = <String>{};
    final serverNums = <String>{};
    for (final v in vouchers) {
      if (v.id.isNotEmpty) serverIds.add(v.id.trim().toLowerCase());
      if (v.voucherNumber.isNotEmpty) serverNums.add(v.voucherNumber.trim().toLowerCase());
    }
    // Only preserve locally processed locks if there is no queued dispatch left or voucher is still in pending server list
    _tallyVouchers = vouchers.where((v) {
      if (v.isProcessed || v.isCancelled || v.isDeleted) return false;
      if (isLocallyProcessedVoucher(v)) return false;
      return v.isWithinLastDays(10);
    }).toList();

    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
        'cache_tally_vouchers_json',
        jsonEncode(_tallyVouchers.map((v) => v.toJson()).toList()),
      );
    } catch (_) {}
  }

  Future<void> upsertTallyVoucher(TallySalesVoucher voucher) async {
    if (voucher.isProcessed || voucher.isCancelled || voucher.isDeleted) {
      await removeTallyVoucherLocally(voucherId: voucher.id, billNumber: voucher.voucherNumber);
      return;
    }
    if (voucher.createdAt != null && !voucher.isWithinLastDays(10)) {
      return;
    }
    if (isLocallyProcessedVoucher(voucher)) return;

    _tallyVouchers.removeWhere((v) =>
        v.id == voucher.id ||
        v.voucherNumber.trim().toLowerCase() == voucher.voucherNumber.trim().toLowerCase());
    _tallyVouchers.insert(0, voucher);
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
        'cache_tally_vouchers_json',
        jsonEncode(_tallyVouchers.map((v) => v.toJson()).toList()),
      );
    } catch (_) {}
  }

  Future<void> markTallyVoucherProcessedLocally({
    String? voucherId,
    String? billNumber,
    bool keepLockUntilSynced = true,
  }) async {
    final idKey = voucherId?.trim().toLowerCase();
    final numKey = billNumber?.trim().toLowerCase();
    if (keepLockUntilSynced) {
      if (idKey != null && idKey.isNotEmpty) _locallyProcessedTallyKeys.add(idKey);
      if (numKey != null && numKey.isNotEmpty) _locallyProcessedTallyKeys.add(numKey);
    }
    _tallyVouchers.removeWhere((v) =>
        (idKey != null && idKey.isNotEmpty && v.id.trim().toLowerCase() == idKey) ||
        (numKey != null && numKey.isNotEmpty && v.voucherNumber.trim().toLowerCase() == numKey));
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
        'cache_tally_vouchers_json',
        jsonEncode(_tallyVouchers.map((v) => v.toJson()).toList()),
      );
      await prefs.setString(
        'cache_tally_processed_keys_json',
        jsonEncode(_locallyProcessedTallyKeys.toList()),
      );
    } catch (_) {}
  }

  Future<void> removeTallyVoucherLocally({String? voucherId, String? billNumber}) async {
    await markTallyVoucherProcessedLocally(
      voucherId: voucherId,
      billNumber: billNumber,
      keepLockUntilSynced: false,
    );
  }

  Future<void> clearProcessedTallyLock({String? voucherId, String? billNumber}) async {
    bool changed = false;
    final idKey = voucherId?.trim().toLowerCase();
    final numKey = billNumber?.trim().toLowerCase();
    if (idKey != null && _locallyProcessedTallyKeys.remove(idKey)) changed = true;
    if (numKey != null && _locallyProcessedTallyKeys.remove(numKey)) changed = true;
    if (changed) {
      try {
        final prefs = await SharedPreferences.getInstance();
        await prefs.setString(
          'cache_tally_processed_keys_json',
          jsonEncode(_locallyProcessedTallyKeys.toList()),
        );
      } catch (_) {}
    }
  }

  /// Records an inward-scanned serial directly into local offline inventory cache
  void recordScannedInwardSerial({
    required String serialNumber,
    required String productId,
    required String modelName,
    String? unitType,
    String inwardType = 'stock_in',
  }) {
    final cleanSerial = serialNumber.trim().toUpperCase();
    final entry = _serials[cleanSerial] ?? <String, dynamic>{};
    entry['p'] = productId;
    entry['m'] = modelName;
    if (unitType != null) entry['u'] = unitType;
    if (inwardType == 'damaged') {
      entry['st'] = 'damaged';
      entry['d'] = false;
      entry['dmg'] = true;
    } else {
      entry['st'] = 'available';
      entry['d'] = false;
      entry['dmg'] = false;
    }
    _serials[cleanSerial] = entry;
    _saveToDisk();
  }

  /// Atomically updates a temporary offline product ID to its genuine server ID across cache and serials
  void remapProductId(String oldTempId, String newRealId, {Product? updatedProduct}) {
    final idx = _products.indexWhere((p) => p.id == oldTempId);
    if (idx != -1) {
      if (updatedProduct != null) {
        _products[idx] = updatedProduct;
      } else {
        _products[idx] = _products[idx].copyWith(id: newRealId);
      }
    } else if (updatedProduct != null) {
      _products.insert(0, updatedProduct);
    }
    ApiService().invalidateProductCache();

    bool changedSerials = false;
    _serials.forEach((sn, data) {
      if (data['p'] == oldTempId) {
        data['p'] = newRealId;
        if (updatedProduct != null) {
          data['m'] = '${updatedProduct.brand} ${updatedProduct.model}'.trim();
        }
        changedSerials = true;
      }
    });

    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_products_json', jsonEncode(_products.map((p) => p.toJson()).toList()));
      if (changedSerials) {
        prefs.setString('cache_serials_snapshot_json', jsonEncode(_serials));
      }
    }).catchError((_) {});
  }

  /// Remaps temporary product IDs inside queued outward dispatches
  void remapDispatchesProductIds(Map<String, String> productMap) {
    bool modified = false;
    for (final d in _queuedDispatches) {
      if (d['product_id'] != null && productMap.containsKey(d['product_id'])) {
        d['product_id'] = productMap[d['product_id']];
        modified = true;
      }
      if (d['items'] is List) {
        for (final item in (d['items'] as List)) {
          if (item is Map && item['product_id'] != null && productMap.containsKey(item['product_id'])) {
            item['product_id'] = productMap[item['product_id']];
            modified = true;
          }
        }
      }
    }
    if (modified) {
      _saveToDisk();
    }
  }

  /// Atomically updates a temporary offline shop ID to its genuine server ID across cache and dispatches
  void remapShopId(String oldTempId, String newRealId, {Shop? updatedShop}) {
    final idx = _shops.indexWhere((s) => s.id == oldTempId);
    if (idx != -1) {
      if (updatedShop != null) {
        _shops[idx] = updatedShop;
      } else {
        _shops[idx] = _shops[idx].copyWith(id: newRealId);
      }
    } else if (updatedShop != null) {
      _shops.insert(0, updatedShop);
    }
    _shops.sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));
    ApiService().invalidateShopCache();

    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_shops_json', jsonEncode(_shops.map((s) => s.toJson()).toList()));
    }).catchError((_) {});
  }

  /// Remaps temporary shop IDs inside queued outward dispatches
  void remapDispatchesShopIds(Map<String, String> shopMap) {
    bool modified = false;
    for (final d in _queuedDispatches) {
      if (d['shop_id'] != null && shopMap.containsKey(d['shop_id'])) {
        d['shop_id'] = shopMap[d['shop_id']];
        modified = true;
      }
    }
    if (modified) {
      _saveToDisk();
    }
  }

  // --- WEBSOCKET EVENT LISTENER ---
  void _listenToWebSocket() {
    _wsSubscription?.cancel();
    _wsSubscription = WebSocketService().stream.listen(
      (event) {
        markOnline();
        _handleWebSocketMessage(event);
      },
      onError: (_) {},
    );

    // Auto-mark online whenever the WebSocket connects
    WebSocketService().isConnectedNotifier.addListener(() {
      if (WebSocketService().isConnected) {
        markOnline();
      }
    });
  }

  void _scheduleDebouncedBackendSync() {
    _wsSyncDebounceTimer?.cancel();
    _wsSyncDebounceTimer = Timer(const Duration(milliseconds: 2500), () {
      final now = DateTime.now();
      if (_lastWsSnapshotSyncAt != null &&
          now.difference(_lastWsSnapshotSyncAt!) < const Duration(seconds: 8)) {
        return;
      }
      _lastWsSnapshotSyncAt = now;
      unawaited(syncFromBackend(silent: true));
    });
  }

  void _handleWebSocketMessage(Map<String, dynamic> json) {
    try {
      final event = json['event']?.toString() ?? json['type']?.toString() ?? '';
      final data = json['data'];

      if (event == 'shop_created' || event == 'shop_updated') {
        if (data is Map<String, dynamic>) {
          try {
            final s = Shop.fromJson(data);
            updateShop(s);
          } catch (_) {}
        }
        _scheduleDebouncedBackendSync();
      } else if (event == 'shop_deleted') {
        final id = data?['id']?.toString();
        if (id != null) {
          removeShop(id);
        }
        _scheduleDebouncedBackendSync();
      } else if (event == 'product_created' || event == 'product_updated') {
        if (data is Map<String, dynamic>) {
          try {
            final p = Product.fromJson(data);
            updateProduct(p);
          } catch (_) {}
        }
        _scheduleDebouncedBackendSync();
      } else if (event == 'product_deleted') {
        final id = data?['id']?.toString();
        if (id != null) {
          removeProduct(id);
        }
        _scheduleDebouncedBackendSync();
      } else if (event == 'stock_updated') {
        if (data is Map<String, dynamic>) {
          final pid = data['product_id']?.toString();
          final rawQty = data['current_stock_qty'];
          final qty = rawQty is int ? rawQty : int.tryParse(rawQty?.toString() ?? '');
          if (pid != null && qty != null) {
            ApiService().updateProductStock(pid, qty);
          }
        }
        ApiService().clearSerialCaches();
        _scheduleDebouncedBackendSync();
      } else if (event == 'serial_updated') {
        if (data is Map<String, dynamic>) {
          final sn = data['serial']?.toString().toUpperCase();
          final status = data['status']?.toString();
          if (sn != null && status != null) {
            final entry = _serials[sn] ?? <String, dynamic>{};
            entry['st'] = status;
            entry['d'] = (status == 'dispatched');
            entry['dmg'] = (status == 'damaged');
            _serials[sn] = entry;
            _saveToDisk();
          }
        }
        ApiService().clearSerialCaches();
        _scheduleDebouncedBackendSync();
      } else if (event == 'serial_deleted') {
        final sn = data?['serial']?.toString().toUpperCase();
        if (sn != null) {
          _serials.remove(sn);
          _saveToDisk();
        }
        ApiService().clearSerialCaches();
        _scheduleDebouncedBackendSync();
      }
    } catch (_) {}
  }

  // --- FULL SNAPSHOT SYNC FROM BACKEND ---
  Future<void> syncFromBackend({bool silent = true}) async {
    if (_isSyncing) return;
    final api = ApiService();
    if (!api.isAuthenticated) return;

    _isSyncing = true;
    if (!silent) isSyncingNotifier.value = true;

    try {
      final prefs = await SharedPreferences.getInstance();
      final token = prefs.getString('access_token');
      final uri = Uri.parse('${api.baseUrl}/sync/snapshot');

      final headers = <String, String>{
        'Content-Type': 'application/json',
        if (api.deviceUid != null) ...{
          'X-Device-Uid': api.deviceUid!,
          'X-Device-Id': api.deviceUid!,
        },
        if (token != null) 'Authorization': 'Bearer $token',
      };

      final res = await http.get(uri, headers: headers).timeout(const Duration(seconds: 8));

      if (res.statusCode == 403) {
        api.handleForbiddenResponse(res);
      }

      if (res.statusCode == 200) {
        final data = res.body.length > 16384
            ? await compute(_decodeSnapshotResponseIsolate, res.body)
            : _decodeSnapshotResponseIsolate(res.body);

        // Update Products
        if (data['products'] is List) {
          final List pList = data['products'];
          final offlineProds = _products.where((p) => p.id.startsWith('offline_')).toList();
          _products = pList.map((p) => Product.fromJson(p)).toList();
          for (final op in offlineProds) {
            if (!_products.any((p) => p.id == op.id)) {
              _products.add(op);
            }
          }
          final prodsRaw = _products.map((p) => p.toJson()).toList();
          final prodsStr = prodsRaw.length > 100
              ? await compute(_encodeJsonIsolate, prodsRaw)
              : jsonEncode(prodsRaw);
          await prefs.setString('cache_products_json', prodsStr);
          api.invalidateProductCache();
        }

        // Update Categories
        if (data['categories'] is List) {
          final List cList = data['categories'];
          final offlineCats = _categories.where((c) => c.id.startsWith('offline_')).toList();
          _categories = cList.map((c) => Category.fromJson(c)).toList();
          for (final oc in offlineCats) {
            if (!_categories.any((c) => c.id == oc.id)) {
              _categories.add(oc);
            }
          }
          await prefs.setString('cache_categories_json', jsonEncode(_categories.map((c) => c.toJson()).toList()));
        }

        // Update Shops
        if (data['shops'] is List) {
          final List sList = data['shops'];
          final offlineShops = _shops.where((s) => s.id.startsWith('offline_')).toList();
          _shops = sList.map((s) => Shop.fromJson(s)).toList();
          for (final os in offlineShops) {
            if (!_shops.any((s) => s.id == os.id)) {
              _shops.add(os);
            }
          }
          final shopsRaw = _shops.map((s) => s.toJson()).toList();
          final shopsStr = shopsRaw.length > 100
              ? await compute(_encodeJsonIsolate, shopsRaw)
              : jsonEncode(shopsRaw);
          await prefs.setString('cache_shops_json', shopsStr);
          api.invalidateShopCache();
        }

        // Update Serials
        if (data['serials'] is Map) {
          final sMap = data['serials'] as Map;
          _serials.clear();
          sMap.forEach((k, v) {
            if (v is Map<String, dynamic>) {
              _serials[k.toString()] = v;
            } else if (v is Map) {
              _serials[k.toString().toUpperCase()] = Map<String, dynamic>.from(v);
            }
          });
          await _saveToDisk(immediate: true);
        }

        _setOnlineStatus(true, triggerQueueSync: false);
        syncStatusNotifier.value = 'Data up to date';
        debugPrint('[OfflineManager] Snapshot successfully synced! Products: ${_products.length}, Categories: ${_categories.length}, Shops: ${_shops.length}, Serials: ${_serials.length}');

        // Silently refresh last 10 days of pending Tally bills so they are cached on disk for offline scanning
        try {
          final now = DateTime.now();
          final today = DateTime(now.year, now.month, now.day);
          final fromDate = today.subtract(const Duration(days: 10));
          await api.getTallyVouchers(
            fromDate: fromDate,
            toDate: today,
            isProcessed: false,
            isCancelled: false,
            limit: 150,
            forceRefresh: true,
          );
        } catch (_) {}
      } else {
        debugPrint('[OfflineManager] Snapshot returned HTTP ${res.statusCode}: ${res.body}');
      }
    } catch (e) {
      debugPrint('[OfflineManager] Sync snapshot failed: $e');
    } finally {
      _isSyncing = false;
      if (!silent) isSyncingNotifier.value = false;
    }
  }

  // --- OFFLINE SCAN CHECK ---
  Map<String, dynamic> checkOutwardSerialOffline(String? productId, String serialNumber) {
    final cleanSerial = serialNumber.trim().toUpperCase();
    final entry = _serials[cleanSerial];

    if (entry != null) {
      final bool isDispatched = entry['d'] == true || entry['st'] == 'dispatched';
      final bool isDamaged = entry['dmg'] == true || entry['st'] == 'damaged';
      final String? regProdId = entry['p'];
      final String regModelName = entry['m'] ?? 'Registered Unit';
      final String? unitType = entry['u'];

      if (isDispatched) {
        return {
          'serial_number': cleanSerial,
          'case': 0,
          'case_name': 'blocked',
          'badge': 'blocked',
          'badge_label': 'Already Dispatched',
          'message': 'Serial "$cleanSerial" has ALREADY been dispatched. (Offline verified)',
          'is_blocked': true,
          'is_dispatched': true,
          'can_dispatch': false,
          'is_matched': true,
          'is_damaged': isDamaged,
          'is_offline': true,
        };
      }

      if (productId != null && productId.isNotEmpty && regProdId != null && regProdId.toLowerCase() != productId.toLowerCase()) {
        return {
          'serial_number': cleanSerial,
          'case': 4,
          'case_name': 'model_mismatch',
          'badge': 'warning',
          'badge_label': isDamaged ? 'Damaged & Model Warning' : 'Model Warning',
          'message': isDamaged
              ? 'This item is damaged and registered under "$regModelName", not the selected model. Are you sure you want to add?'
              : 'Serial is registered under "$regModelName", not the selected model. (Offline verified)',
          'requires_confirmation': true,
          'is_blocked': false,
          'is_dispatched': false,
          'can_dispatch': true,
          'is_matched': false,
          'is_damaged': isDamaged,
          'registered_model_name': regModelName,
          'registered_product_id': regProdId,
          'current_status': entry['st'],
          'unit_type': unitType,
          'is_offline': true,
        };
      }

      if (isDamaged) {
        return {
          'serial_number': cleanSerial,
          'case': 3,
          'case_name': 'status_warning',
          'badge': 'warning',
          'badge_label': 'Damaged',
          'message': 'This item is damaged. Are you sure you want to add? (Offline verified)',
          'requires_confirmation': true,
          'is_blocked': false,
          'is_dispatched': false,
          'can_dispatch': true,
          'is_matched': true,
          'is_damaged': true,
          'registered_model_name': regModelName,
          'registered_product_id': regProdId,
          'current_status': 'damaged',
          'unit_type': unitType,
          'is_offline': true,
        };
      }

      // Available matched unit
      return {
        'serial_number': cleanSerial,
        'case': 1,
        'case_name': 'matched',
        'badge': 'matched',
        'badge_label': 'Matched',
        'message': 'Available and matched to model. (Offline verified)',
        'requires_confirmation': false,
        'is_blocked': false,
        'is_dispatched': false,
        'can_dispatch': true,
        'is_matched': true,
        'is_damaged': false,
        'registered_model_name': regModelName,
        'registered_product_id': regProdId,
        'current_status': 'available',
        'unit_type': unitType,
        'is_offline': true,
      };
    }

    // Not found in cache -> Case 2 Unmatched pre-go-live stock
    return {
      'serial_number': cleanSerial,
      'case': 2,
      'case_name': 'unmatched',
      'badge': 'unmatched',
      'badge_label': 'Not in system, will be recorded',
      'message': 'Not in system (pre-go-live stock). Will be recorded offline.',
      'requires_confirmation': false,
      'is_blocked': false,
      'is_dispatched': false,
      'can_dispatch': true,
      'is_matched': false,
      'is_damaged': false,
      'is_offline': true,
    };
  }

  // --- OFFLINE INWARD VALIDATION ---
  Map<String, dynamic> validateInwardSerialOffline(
    String? productId,
    String serialNumber, {
    String inwardType = 'stock_in',
  }) {
    final cleanSerial = serialNumber.trim().toUpperCase();
    final entry = _serials[cleanSerial];

    if (inwardType == 'stock_in') {
      if (entry != null && entry['st'] == 'available') {
        return {
          'is_valid': false,
          'message': 'Serial "$cleanSerial" is already in stock (${entry['m'] ?? ""}).',
          'is_duplicate': true,
        };
      }
      return {
        'is_valid': true,
        'message': 'Valid for stock in (Offline verified)',
        'requires_confirmation': false,
      };
    }

    // return or damaged
    if (entry != null) {
      final bool isDispatched = entry['st'] == 'dispatched' || entry['d'] == true;
      return {
        'is_valid': true,
        'requires_confirmation': !isDispatched,
        'message': isDispatched
            ? 'Matched to previously dispatched unit (${entry['m']}).'
            : 'Serial is currently marked as ${entry['st']} in local inventory.',
        'registered_model_id': entry['p'],
        'registered_model_name': entry['m'],
        'unit_type': entry['u'],
      };
    }

    // Not in local cache -> prompt for model
    return {
      'is_valid': true,
      'requires_confirmation': true,
      'message': 'Serial not found in local inventory. Please assign model.',
    };
  }

  /// Syncs live server outward check response into local offline serials map
  void updateSerialFromCheckOutward(String serialNumber, Map<String, dynamic> data) {
    final cleanSerial = serialNumber.trim().toUpperCase();
    final isDispatched = data['is_already_dispatched'] == true || data['is_dispatched'] == true;
    final isDamaged = data['is_damaged'] == true;
    final status = isDispatched ? 'dispatched' : (isDamaged ? 'damaged' : (data['current_status'] ?? 'available'));

    final entry = _serials[cleanSerial] ?? <String, dynamic>{};
    entry['st'] = status;
    entry['d'] = isDispatched;
    entry['dmg'] = isDamaged;
    if (data['registered_model_id'] != null) {
      entry['p'] = data['registered_model_id'].toString();
    }
    if (data['registered_model_name'] != null) {
      entry['m'] = data['registered_model_name'].toString();
    }
    if (data['unit_type'] != null) {
      entry['u'] = data['unit_type'].toString();
    }
    _serials[cleanSerial] = entry;
  }

  /// Syncs live server inward validation response into local offline serials map
  void updateSerialFromValidateInward(String serialNumber, Map<String, dynamic> data, {String inwardType = 'stock_in'}) {
    final cleanSerial = serialNumber.trim().toUpperCase();
    final entry = _serials[cleanSerial] ?? <String, dynamic>{};
    if (inwardType == 'stock_in' && data['is_valid'] == true) {
      entry['st'] = 'available';
      entry['d'] = false;
      entry['dmg'] = false;
    } else if (inwardType == 'damaged' && data['is_valid'] == true) {
      entry['st'] = 'damaged';
      entry['d'] = false;
      entry['dmg'] = true;
    }
    if (data['registered_model_id'] != null) {
      entry['p'] = data['registered_model_id'].toString();
    }
    if (data['registered_model_name'] != null) {
      entry['m'] = data['registered_model_name'].toString();
    }
    if (data['unit_type'] != null) {
      entry['u'] = data['unit_type'].toString();
    }
    _serials[cleanSerial] = entry;
  }

  /// Removes serial from offline cache when deleted on server
  void removeSerial(String serialNumber) {
    final cleanSerial = serialNumber.trim().toUpperCase();
    _serials.remove(cleanSerial);
    _saveToDisk();
  }

  // --- OFFLINE SERIAL LIFECYCLE LOOKUP ---
  SerialLookupDetail lookupSerialOffline(String serialNumber) {
    final cleanSerial = serialNumber.trim().toUpperCase();
    final entry = _serials[cleanSerial];

    // Check if it's currently queued in pending offline dispatches
    Map<String, dynamic>? pendingDispatch;
    for (var d in _queuedDispatches) {
      final items = d['items'] as List?;
      if (items != null) {
        for (var it in items) {
          final sList = it['serials'] as List?;
          if (sList != null) {
            for (var s in sList) {
              final sn = (s is Map ? s['serial_number'] : s)?.toString().toUpperCase();
              if (sn == cleanSerial) {
                pendingDispatch = d;
                break;
              }
            }
          }
        }
      }
      final sNums = d['serial_numbers'] as List?;
      if (sNums != null && sNums.any((s) => s.toString().toUpperCase() == cleanSerial)) {
        pendingDispatch = d;
      }
      if (pendingDispatch != null) break;
    }

    if (entry != null) {
      final String? prodId = entry['p'] as String?;
      final Product? prod = (prodId != null) ? getProductById(prodId) : null;
      final String rawStatus = (entry['st'] as String? ?? 'available').toLowerCase();
      final bool isDispatched = entry['d'] == true || rawStatus == 'dispatched' || pendingDispatch != null;
      final bool isDamaged = entry['dmg'] == true || rawStatus == 'damaged';
      final String? unitType = entry['u'] as String?;
      final String modelName = prod?.model ?? entry['m'] as String? ?? 'Registered Unit';
      final String productName = prod?.name ?? entry['m'] as String? ?? 'Cached Product';
      final String? brand = prod?.brand;

      String? shopName = entry['sn'] as String?;
      String? shopCity = entry['sc'] as String?;

      if (pendingDispatch != null) {
        final sId = pendingDispatch['shop_id']?.toString();
        if (sId != null) {
          final shop = getShopById(sId);
          shopName = shop?.name;
          shopCity = shop?.city;
        }
      }

      String statusLabel;
      String effStatus;
      if (pendingDispatch != null) {
        statusLabel = 'Dispatched (Offline Queue)';
        effStatus = 'dispatched';
      } else if (isDamaged) {
        statusLabel = 'Damaged (Offline Cache)';
        effStatus = 'damaged';
      } else if (isDispatched) {
        statusLabel = 'Dispatched (Offline Cache)';
        effStatus = 'dispatched';
      } else {
        statusLabel = 'Available in Godown (Offline Cache)';
        effStatus = 'available';
      }

      final List<SerialHistoryEntry> history = [];

      if (pendingDispatch != null) {
        history.add(
          SerialHistoryEntry(
            id: 'offline_queue',
            action: 'DISPATCH_QUEUED',
            fromStatus: 'available',
            toStatus: 'dispatched',
            shopName: shopName,
            shopCity: shopCity,
            userName: 'Device (Offline Queue)',
            createdAt: pendingDispatch['timestamp']?.toString() ?? DateTime.now().toIso8601String(),
            remarks: 'Dispatched offline (Bill: ${pendingDispatch['bill_number'] ?? 'N/A'}). Awaiting server sync.',
          ),
        );
      }

      history.add(
        SerialHistoryEntry(
          id: 'offline_snapshot',
          action: isDispatched ? 'OUTWARD_DISPATCH' : (isDamaged ? 'DAMAGED_STATUS' : 'INWARD_VERIFIED'),
          fromStatus: null,
          toStatus: effStatus,
          shopName: shopName,
          shopCity: shopCity,
          userName: 'Local Cache',
          createdAt: DateTime.now().toIso8601String(),
          remarks: 'Unit verified in local godown snapshot.${unitType != null ? " [Unit: $unitType]" : ""}',
        ),
      );

      return SerialLookupDetail(
        serialNumber: cleanSerial,
        isTracked: true,
        status: effStatus,
        productName: productName,
        brand: brand,
        model: modelName,
        lastShopName: shopName,
        lastShopCity: shopCity,
        statusLabel: statusLabel,
        history: history,
      );
    }

    // If not in cache but in offline pending dispatch
    if (pendingDispatch != null) {
      final sId = pendingDispatch['shop_id']?.toString();
      final shop = sId != null ? getShopById(sId) : null;
      return SerialLookupDetail(
        serialNumber: cleanSerial,
        isTracked: false,
        status: 'dispatched',
        productName: 'Recorded Stock (Pre-go-live)',
        model: 'Pre-go-live Stock',
        lastShopName: shop?.name,
        lastShopCity: shop?.city,
        statusLabel: 'Dispatched (Offline Queue)',
        history: [
          SerialHistoryEntry(
            id: 'offline_queue',
            action: 'DISPATCH_QUEUED',
            fromStatus: 'unmatched',
            toStatus: 'dispatched',
            shopName: shop?.name,
            shopCity: shop?.city,
            userName: 'Device (Offline)',
            createdAt: pendingDispatch['timestamp']?.toString() ?? DateTime.now().toIso8601String(),
            remarks: 'Dispatched as unmatched pre-go-live stock offline (Bill: ${pendingDispatch['bill_number'] ?? 'N/A'}).',
          ),
        ],
      );
    }

    // Completely unknown in local offline cache
    return SerialLookupDetail(
      serialNumber: cleanSerial,
      isTracked: false,
      status: 'unknown',
      productName: 'Not in Offline Cache',
      model: 'Unknown Model',
      statusLabel: 'Not in Offline Cache',
      history: [
        SerialHistoryEntry(
          id: 'not_found',
          action: 'OFFLINE_VERIFICATION',
          fromStatus: null,
          toStatus: 'not_found',
          userName: 'Device Scanner',
          createdAt: DateTime.now().toIso8601String(),
          remarks: 'Serial "$cleanSerial" is not present in local offline database (${_serials.length} units cached). Connect to server to query archived database logs.',
        ),
      ],
    );
  }

  // --- RECORD SERIAL IN LOCAL CACHE ---
  void recordLocalDispatch(String serial, {String? productId, String? modelName}) {
    final clean = serial.trim().toUpperCase();
    _serials[clean] = {
      'p': productId,
      'm': modelName ?? 'Dispatched Unit',
      'st': 'dispatched',
      'd': true,
      'dmg': false,
    };
    _saveToDisk();
  }

  // --- OFFLINE DISPATCH QUEUE ---
  Future<void> queueDispatch(Map<String, dynamic> dispatchPayload) async {
    _queuedDispatches.add(dispatchPayload);
    pendingDispatchCountNotifier.value = _queuedDispatches.length;
    await _saveToDisk(immediate: true);

    // Also mark each serial in local memory as dispatched right away to prevent reuse
    if (dispatchPayload['items'] is List) {
      for (var item in dispatchPayload['items']) {
        if (item['serials'] is List) {
          for (var s in item['serials']) {
            final sn = (s is Map ? s['serial_number'] : s)?.toString();
            if (sn != null) {
              recordLocalDispatch(sn, productId: item['product_id']?.toString());
            }
          }
        }
      }
    }

    final tallyVchId = dispatchPayload['tally_voucher_id']?.toString();
    final tallyBillNo = dispatchPayload['bill_number']?.toString();
    if ((tallyVchId != null && tallyVchId.isNotEmpty) || (tallyBillNo != null && tallyBillNo.isNotEmpty)) {
      await markTallyVoucherProcessedLocally(
        voucherId: tallyVchId,
        billNumber: tallyBillNo,
      );
    }

    // Enqueue into OfflineQueueService so it is fully inspectable in OfflineQueueScreen
    final shopId = dispatchPayload['shop_id']?.toString() ?? '';
    final shop = getShopById(shopId);
    final shopName = dispatchPayload['shop_name'] ?? shop?.name ?? 'Shop';
    final items = dispatchPayload['items'] as List? ?? [];
    int totalUnits = 0;
    for (var it in items) {
      if (it is Map) {
        final sList = it['serials'] ?? it['serial_numbers'];
        if (sList is List) totalUnits += sList.length;
      }
    }
    final queuedAt = DateTime.tryParse(dispatchPayload['created_at']?.toString() ?? '') ?? DateTime.now();
    final localQueued = queuedAt.toLocal();
    final localYmd = '${localQueued.year}-${localQueued.month.toString().padLeft(2, '0')}-${localQueued.day.toString().padLeft(2, '0')}';
    dispatchPayload['created_at'] ??= queuedAt.toUtc().toIso8601String();
    dispatchPayload['transaction_date'] ??= localYmd;

    final batch = QueuedBatch(
      id: dispatchPayload['client_request_id']?.toString() ?? DateTime.now().millisecondsSinceEpoch.toString(),
      type: QueueType.outward,
      createdAt: queuedAt,
      payload: Map<String, dynamic>.from(dispatchPayload),
      description: 'Outward: $shopName ($totalUnits units)',
    );
    await OfflineQueueService().enqueue(batch);

    // Immediately try to auto-sync if connection is available or probe health
    if (isOnlineNotifier.value) {
      unawaited(syncPendingDispatches(force: true));
    } else {
      unawaited(checkServerHealth(timeoutSeconds: 1));
    }
  }

  bool _isSyncingDispatches = false;

  Future<void> syncPendingDispatches({bool force = false}) async {
    if (_isSyncingDispatches) return;
    if (!isOnlineNotifier.value) return;
    if (!force &&
        _lastDispatchSyncAttemptAt != null &&
        DateTime.now().difference(_lastDispatchSyncAttemptAt!) < const Duration(seconds: 20)) {
      return;
    }

    _isSyncingDispatches = true;
    _lastDispatchSyncAttemptAt = DateTime.now();
    try {
      // 1. Drain all items from OfflineQueueService
      try {
        await OfflineQueueService().syncAll();
      } catch (_) {}

      // 2. Clear _queuedDispatches to prevent duplicate submission
      _queuedDispatches.clear();
      pendingDispatchCountNotifier.value = 0;
      await _saveToDisk(immediate: true);

      final api = ApiService();
      final List<Map<String, dynamic>> remaining = [];

      for (var dispatch in List<Map<String, dynamic>>.from(_queuedDispatches)) {
        try {
          final bool isMulti = dispatch.containsKey('items');
          final dispTs = DateTime.tryParse(dispatch['created_at']?.toString() ?? '');
          final dispDate = dispatch['transaction_date']?.toString();
          if (isMulti) {
            final rawItems = dispatch['items'] as List;
            final items = rawItems.map((e) => Map<String, dynamic>.from(e as Map)).toList();
            await api.submitOutwardMultiBatch(
              shopId: dispatch['shop_id'],
              items: items,
              billNumber: dispatch['bill_number'],
              deliveryReference: dispatch['delivery_reference'],
              remarks: dispatch['remarks'],
              clientRequestId: dispatch['client_request_id'],
              transactionDate: dispDate,
              createdAt: dispTs,
            );
          } else {
            final serials = (dispatch['serial_numbers'] as List).map((e) => e.toString()).toList();
            await api.submitOutwardBatch(
              shopId: dispatch['shop_id'],
              productId: dispatch['product_id'],
              serialNumbers: serials,
              unitTypes: dispatch['unit_types'] != null ? Map<String, String>.from(dispatch['unit_types']) : null,
              billNumber: dispatch['bill_number'],
              deliveryReference: dispatch['delivery_reference'],
              remarks: dispatch['remarks'],
              transactionDate: dispDate,
              createdAt: dispTs,
            );
          }
          // Successfully synced!
          continue;
        } catch (e) {
          final errStr = e.toString().toLowerCase();
          if (errStr.contains('already been dispatched') || errStr.contains('duplicate')) {
            // Already processed on server, safely mark as synced
            debugPrint('[OfflineManager] Item already processed on server: $e');
            continue;
          }
          debugPrint('Failed to sync queued dispatch: $e');
          remaining.add(dispatch);
        }
      }

      _queuedDispatches = remaining;
      pendingDispatchCountNotifier.value = remaining.length;
      await _saveToDisk(immediate: true);

      if (remaining.isEmpty) {
        syncStatusNotifier.value = 'All offline dispatches synced';
        unawaited(syncFromBackend(silent: true));
      }
    } finally {
      _isSyncingDispatches = false;
    }
  }
}
