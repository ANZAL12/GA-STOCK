import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';
import 'package:flutter/foundation.dart' show ValueNotifier, debugPrint;
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uuid/uuid.dart';
import '../models/models.dart';
import 'background_sync_service.dart';
import 'offline_manager.dart';
import 'offline_queue_service.dart';

class ApiService {
  static final ApiService _instance = ApiService._internal();
  factory ApiService() => _instance;
  ApiService._internal();

  static const String defaultBaseUrl = 'http://100.66.97.14:8000/api/v1';

  http.Client _client = http.Client();

  void _resetClient() {
    try {
      _client.close();
    } catch (_) {}
    _client = http.Client();
  }

  String _baseUrl = defaultBaseUrl;
  String? _accessToken;
  String? _refreshToken;
  User? _currentUser;
  String? _deviceUid;
  bool _isDeviceApproved = false;

  // --- TWO-TIER CACHE (RAM + PERSISTENT DISK) ---
  List<Product>? _cachedProducts;
  List<Category>? _cachedCategories;
  List<Shop>? _cachedShops;
  List<BillListItem>? _cachedBills;
  List<TallySalesVoucher>? _cachedTallyVouchers;
  TallyStatus? _cachedTallyStatus;
  DateTime? _productsCacheTime;
  DateTime? _categoriesCacheTime;
  DateTime? _shopsCacheTime;
  DateTime? _billsCacheTime;
  DateTime? _tallyVouchersCacheTime;
  DateTime? _tallyStatusCacheTime;

  // Recent serial check cache: key is "$productId:$serial" -> response Map
  final Map<String, Map<String, dynamic>> _outwardSerialCheckCache = {};
  final Map<String, Map<String, dynamic>> _inwardSerialValidateCache = {};
  final Map<String, Future<Map<String, dynamic>>> _inFlightOutwardChecks = {};
  final Map<String, Future<Map<String, dynamic>>> _inFlightInwardChecks = {};

  /// Live notifier when an automatic Tally sales voucher is detected
  final ValueNotifier<TallySalesVoucher?> latestTallyBillNotifier = ValueNotifier<TallySalesVoucher?>(null);

  /// Live notifier when a Tally sales voucher has been marked processed
  final ValueNotifier<String?> tallyBillProcessedNotifier = ValueNotifier<String?>(null);

  /// Live notifier when the current logged in user account is deactivated / disabled by admin
  final ValueNotifier<String?> userDisabledNotifier = ValueNotifier<String?>(null);

  /// Live notifier when the current device is deleted or deactivated by admin
  final ValueNotifier<String?> deviceRevokedNotifier = ValueNotifier<String?>(null);

  Timer? _accountCheckTimer;

  void triggerUserDisabled([String? reason]) {
    final message = reason ?? 'Your user account has been deactivated by the administrator.';
    if (userDisabledNotifier.value != message) {
      userDisabledNotifier.value = message;
    }
  }

  void clearUserDisabled() {
    userDisabledNotifier.value = null;
  }

  void triggerDeviceRevoked([String? reason]) {
    final message = reason ?? 'This device has been removed or deactivated by the administrator.';
    _isDeviceApproved = false;
    SharedPreferences.getInstance()
        .then((prefs) => prefs.setBool('device_approved', false))
        .catchError((_) => false);
    if (deviceRevokedNotifier.value != message) {
      deviceRevokedNotifier.value = message;
    }
  }

  void clearDeviceRevoked() {
    deviceRevokedNotifier.value = null;
  }

  void handleForbiddenResponse(http.Response res) {
    _checkResponseForDisabledUser(res);
  }

  void _checkResponseForDisabledUser(http.Response res) {
    if (res.statusCode == 403) {
      final bodyStr = res.body.toLowerCase();
      if (bodyStr.contains('device') &&
          (bodyStr.contains('revoked') ||
              bodyStr.contains('removed') ||
              bodyStr.contains('not registered') ||
              bodyStr.contains('awaiting') ||
              bodyStr.contains('approval'))) {
        triggerDeviceRevoked('This device has been removed or deactivated by the administrator.');
        return;
      }
      if (bodyStr.contains('deactivated') ||
          bodyStr.contains('disabled') ||
          bodyStr.contains('inactive user') ||
          bodyStr.contains('contact admin')) {
        triggerUserDisabled('Your user account has been deactivated by the administrator.');
      }
    }
  }

  void startAccountStatusWatcher() {
    _accountCheckTimer?.cancel();
    _accountCheckTimer = Timer.periodic(const Duration(seconds: 15), (_) async {
      if (_currentUser == null || _accessToken == null) return;
      try {
        final res = await _client.get(
          Uri.parse('$_baseUrl/auth/me'),
          headers: _headers(),
        ).timeout(const Duration(seconds: 5));
        _checkResponseForDisabledUser(res);
      } catch (_) {}
    });
  }

  void stopAccountStatusWatcher() {
    _accountCheckTimer?.cancel();
    _accountCheckTimer = null;
  }

  void clearLatestTallyBill() {
    latestTallyBillNotifier.value = null;
  }

  void clearSerialCaches() {
    _outwardSerialCheckCache.clear();
    _inwardSerialValidateCache.clear();
    _inFlightOutwardChecks.clear();
    _inFlightInwardChecks.clear();
  }

  void clearSerialCheckCache() {
    clearSerialCaches();
  }

  /// Refreshes in-memory caches from OfflineManager after native background service updates disk.
  void syncFromOfflineCache() {
    final offline = OfflineManager();
    if (offline.products.isNotEmpty) {
      _cachedProducts = List<Product>.from(offline.products);
      _productsCacheTime = DateTime.now();
    }
    if (offline.categories.isNotEmpty) {
      _cachedCategories = List<Category>.from(offline.categories);
      _categoriesCacheTime = DateTime.now();
    }
    if (offline.shops.isNotEmpty) {
      _cachedShops = List<Shop>.from(offline.shops);
      _shopsCacheTime = DateTime.now();
    }
    final tv = offline.tallyVouchers;
    _cachedTallyVouchers = List<TallySalesVoucher>.from(tv);
    _tallyVouchersCacheTime = DateTime.now();
  }

  String get baseUrl => _baseUrl;
  User? get currentUser => _currentUser;
  String? get deviceUid => _deviceUid;
  bool get isDeviceApproved => _isDeviceApproved;
  bool get isAuthenticated => _accessToken != null && _currentUser != null;

  List<Product>? get cachedProducts => _cachedProducts;
  List<Category>? get cachedCategories => _cachedCategories;
  List<Shop>? get cachedShops => _cachedShops;
  List<BillListItem>? get cachedBills => _cachedBills;
  List<TallySalesVoucher>? get cachedTallyVouchers => _cachedTallyVouchers;
  TallyStatus? get cachedTallyStatus => _cachedTallyStatus;

  void invalidateBillsCache() {
    _cachedBills = null;
    _billsCacheTime = null;
  }

  void invalidateTallyVouchersCache() {
    _cachedTallyVouchers = null;
    _tallyVouchersCacheTime = null;
    _cachedTallyStatus = null;
    _tallyStatusCacheTime = null;
  }

  void updateCachedCategory(Category cat) {
    _cachedCategories ??= [];
    final idx = _cachedCategories!.indexWhere((c) => c.id == cat.id);
    if (idx != -1) {
      _cachedCategories![idx] = cat;
    } else {
      _cachedCategories!.add(cat);
      _cachedCategories!.sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));
    }
    _categoriesCacheTime = DateTime.now();
  }

  void removeCachedCategory(String id) {
    _cachedCategories?.removeWhere((c) => c.id == id);
    _categoriesCacheTime = DateTime.now();
  }

  Future<void> init() async {
    final prefs = await SharedPreferences.getInstance();

    // 1. Base URL
    final savedUrl = prefs.getString('base_url');
    if (savedUrl != null && savedUrl.trim().isNotEmpty) {
      _baseUrl = savedUrl.trim();
    } else {
      _baseUrl = defaultBaseUrl;
      await prefs.setString('base_url', defaultBaseUrl);
    }

    // 2. Persistent hardware Device UID
    String? uid = prefs.getString('device_uid');
    if (uid == null || uid.isEmpty) {
      uid = const Uuid().v4();
      await prefs.setString('device_uid', uid);
    }
    _deviceUid = uid;

    // 3. Saved tokens
    _accessToken = prefs.getString('access_token');
    _refreshToken = prefs.getString('refresh_token');
    final userJson = prefs.getString('user_profile');
    if (userJson != null) {
      try {
        _currentUser = User.fromJson(jsonDecode(userJson));
      } catch (_) {}
    }

    // 4. Load persisted catalogs from disk for 0ms cold start
    final productsJson = prefs.getString('cache_products_json');
    if (productsJson != null) {
      try {
        final List list = jsonDecode(productsJson);
        _cachedProducts = list.map((p) => Product.fromJson(p)).toList();
        _productsCacheTime = DateTime.now();
      } catch (_) {}
    }

    final categoriesJson = prefs.getString('cache_categories_json');
    if (categoriesJson != null) {
      try {
        final List list = jsonDecode(categoriesJson);
        _cachedCategories = list.map((c) => Category.fromJson(c)).toList();
        _categoriesCacheTime = DateTime.now();
      } catch (_) {}
    }

    final shopsJson = prefs.getString('cache_shops_json');
    if (shopsJson != null) {
      try {
        final List list = jsonDecode(shopsJson);
        _cachedShops = list.map((s) => Shop.fromJson(s)).toList();
        _shopsCacheTime = DateTime.now();
      } catch (_) {}
    }

    // 5. Saved device approval status
    _isDeviceApproved = prefs.getBool('device_approved') ?? false;

    // 6. Start background account watcher if logged in
    if (_currentUser != null && _accessToken != null) {
      startAccountStatusWatcher();
    }
  }

  Future<void> setBaseUrl(String url) async {
    String cleanUrl = url.trim();
    if (cleanUrl.endsWith('/')) {
      cleanUrl = cleanUrl.substring(0, cleanUrl.length - 1);
    }
    if (!cleanUrl.endsWith('/api/v1')) {
      cleanUrl = '$cleanUrl/api/v1';
    }
    _baseUrl = cleanUrl;
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('base_url', _baseUrl);
  }

  Map<String, String> _headers() {
    final headers = <String, String>{
      'Content-Type': 'application/json',
    };
    if (_deviceUid != null) {
      headers['X-Device-Uid'] = _deviceUid!;
      headers['X-Device-Id'] = _deviceUid!;
    }
    if (_accessToken != null) {
      headers['Authorization'] = 'Bearer $_accessToken';
    }
    return headers;
  }

  /// Read-only device status check (does not re-register a deleted device).
  Future<bool> checkDeviceStatus() async {
    if (_deviceUid == null) await init();
    try {
      final uri = Uri.parse('$_baseUrl/devices/status')
          .replace(queryParameters: {'device_uid': _deviceUid!});
      final res = await _client.get(uri, headers: {'Content-Type': 'application/json'}).timeout(const Duration(seconds: 4));
      if (res.statusCode == 200) {
        final data = jsonDecode(res.body);
        _isDeviceApproved = data['registered'] == true && data['is_active'] == true;
        final prefs = await SharedPreferences.getInstance();
        await prefs.setBool('device_approved', _isDeviceApproved);
        OfflineManager().markOnline();
        return _isDeviceApproved;
      }
      return _isDeviceApproved;
    } catch (_) {
      OfflineManager().markOffline();
      return _isDeviceApproved;
    }
  }

  // --- DEVICE REGISTRATION & APPROVAL ---
  Future<bool> checkOrRegisterDevice({String? label}) async {
    if (_deviceUid == null) await init();

    try {
      final res = await _client.post(
        Uri.parse('$_baseUrl/devices/register'),
        headers: {'Content-Type': 'application/json'},
        body: jsonEncode({
          'device_uid': _deviceUid,
          'label': label ?? 'Android Godown Scanner',
        }),
      ).timeout(const Duration(seconds: 4));

      if (res.statusCode == 200 || res.statusCode == 201) {
        final data = jsonDecode(res.body);
        _isDeviceApproved = data['is_active'] == true;
        final prefs = await SharedPreferences.getInstance();
        await prefs.setBool('device_approved', _isDeviceApproved);
        OfflineManager().markOnline();
        return _isDeviceApproved;
      }
      return false;
    } catch (e) {
      // If offline or network unreachable, fallback to previously approved state
      OfflineManager().markOffline();
      return _isDeviceApproved;
    }
  }

  // --- AUTHENTICATION ---
  Future<User> login(String username, String password) async {
    final res = await _client.post(
      Uri.parse('$_baseUrl/auth/login'),
      headers: _headers(),
      body: jsonEncode({
        'username': username.trim().toLowerCase(),
        'password': password,
      }),
    );

    if (res.statusCode == 200) {
      final data = jsonDecode(res.body);
      _accessToken = data['access_token'];
      _refreshToken = data['refresh_token'];
      _currentUser = User.fromJson(data['user']);

      final prefs = await SharedPreferences.getInstance();
      await prefs.setString('access_token', _accessToken!);
      await prefs.setString('refresh_token', _refreshToken!);
      await prefs.setString('user_profile', jsonEncode(data['user']));

      startAccountStatusWatcher();
      unawaited(BackgroundSyncService().start());

      return _currentUser!;
    } else {
      String msg = 'Login failed';
      try {
        final err = jsonDecode(res.body);
        msg = err['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<void> logout() async {
    stopAccountStatusWatcher();
    unawaited(BackgroundSyncService().stop());
    _accessToken = null;
    _refreshToken = null;
    _currentUser = null;
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove('access_token');
    await prefs.remove('refresh_token');
    await prefs.remove('user_profile');
  }

  // --- TOKEN REFRESH & AUTHENTICATED REQUEST HELPERS ---
  Future<bool>? _refreshFuture;

  Future<bool> _refreshTokenNow() async {
    if (_refreshFuture != null) {
      return _refreshFuture!;
    }
    _refreshFuture = _doRefreshToken();
    try {
      return await _refreshFuture!;
    } finally {
      _refreshFuture = null;
    }
  }

  Future<bool> _doRefreshToken() async {
    if (_refreshToken == null || _refreshToken!.isEmpty) return false;
    try {
      final res = await _client.post(
        Uri.parse('$_baseUrl/auth/refresh'),
        headers: {'Content-Type': 'application/json'},
        body: jsonEncode({'refresh_token': _refreshToken}),
      );
      if (res.statusCode == 200) {
        final data = jsonDecode(res.body);
        _accessToken = data['access_token'];
        final prefs = await SharedPreferences.getInstance();
        await prefs.setString('access_token', _accessToken!);
        return true;
      } else if (res.statusCode == 401 || res.statusCode == 403) {
        _checkResponseForDisabledUser(res);
        await logout();
      }
    } catch (_) {}
    return false;
  }

  bool _isTransientNetworkError(dynamic e) {
    if (e is TimeoutException) return true;
    final msg = e.toString().toLowerCase();
    return msg.contains('socketexception') ||
        msg.contains('connection closed') ||
        msg.contains('connection reset') ||
        msg.contains('broken pipe') ||
        msg.contains('failed host lookup') ||
        msg.contains('network is unreachable') ||
        msg.contains('clientexception') ||
        msg.contains('software caused connection abort');
  }

  String formatNetworkError(dynamic e) {
    if (e is TimeoutException) {
      return 'Connection timed out. Server response took too long.';
    }
    final msg = e.toString().toLowerCase();
    if (msg.contains('socketexception') ||
        msg.contains('connection refused') ||
        msg.contains('failed host lookup') ||
        msg.contains('network is unreachable')) {
      return 'Cannot reach server. Please check your vpn connection.';
    }
    return e.toString().replaceAll('Exception: ', '');
  }

  Future<http.Response> _authenticatedGet(Uri uri, {int maxRetries = 2}) async {
    int attempts = 0;
    while (true) {
      attempts++;
      try {
        var res = await _client.get(uri, headers: _headers()).timeout(const Duration(seconds: 10));
        if (res.statusCode == 401 && _refreshToken != null) {
          final refreshed = await _refreshTokenNow();
          if (refreshed) {
            res = await _client.get(uri, headers: _headers()).timeout(const Duration(seconds: 10));
          }
        }
        _checkResponseForDisabledUser(res);
        if (res.statusCode >= 200 && res.statusCode < 500) {
          OfflineManager().markOnline();
        }
        return res;
      } catch (e) {
        if (attempts <= maxRetries && _isTransientNetworkError(e)) {
          _resetClient(); // Discard dead socket pool
          await Future.delayed(Duration(milliseconds: 200 * attempts));
          continue;
        }
        throw Exception(formatNetworkError(e));
      }
    }
  }

  Future<http.Response> _authenticatedPost(Uri uri, {Object? body, int maxRetries = 1}) async {
    int attempts = 0;
    while (true) {
      attempts++;
      try {
        var res = await _client.post(uri, headers: _headers(), body: body).timeout(const Duration(seconds: 14));
        if (res.statusCode == 401 && _refreshToken != null) {
          final refreshed = await _refreshTokenNow();
          if (refreshed) {
            res = await _client.post(uri, headers: _headers(), body: body).timeout(const Duration(seconds: 14));
          }
        }
        _checkResponseForDisabledUser(res);
        if (res.statusCode >= 200 && res.statusCode < 500) {
          OfflineManager().markOnline();
        }
        return res;
      } catch (e) {
        if (attempts <= maxRetries && _isTransientNetworkError(e)) {
          _resetClient(); // Discard dead socket pool
          await Future.delayed(Duration(milliseconds: 250 * attempts));
          continue;
        }
        throw Exception(formatNetworkError(e));
      }
    }
  }

  // --- PRODUCTS & SHOPS CACHED METHODS ---

  /// Pre-warms the catalog caches in background so screens open in 0ms
  void preWarmCache() {
    if (_cachedProducts == null) {
      _fetchAndCacheProducts().catchError((_) => <Product>[]);
    }
    if (_cachedShops == null) {
      _fetchAndCacheShops().catchError((_) => <Shop>[]);
    }
  }

  /// Live update of single product in cache (e.g. from WebSocket push)
  void updateCachedProduct(Product product) {
    if (_cachedProducts == null) {
      _cachedProducts = [product];
    } else {
      final idx = _cachedProducts!.indexWhere((p) => p.id == product.id);
      if (idx != -1) {
        _cachedProducts![idx] = product;
      } else {
        _cachedProducts!.insert(0, product);
      }
    }
    // Update disk cache asynchronously
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_products_json', jsonEncode(_cachedProducts!.map((p) => p.toJson()).toList()));
    }).catchError((_) {});
  }

  /// Live update of a product's stock count in RAM and disk cache (e.g. from WebSocket push)
  void updateProductStock(String productId, int newQty) {
    if (_cachedProducts == null) return;
    final idx = _cachedProducts!.indexWhere((p) => p.id == productId);
    if (idx != -1) {
      _cachedProducts![idx] = _cachedProducts![idx].copyWith(currentStockQty: newQty);
      _productsCacheTime = DateTime.now();
      SharedPreferences.getInstance().then((prefs) {
        prefs.setString('cache_products_json', jsonEncode(_cachedProducts!.map((p) => p.toJson()).toList()));
      }).catchError((_) {});
    } else {
      _refreshProductsInBackground();
    }
  }

  /// Invalidate products cache so subsequent getProducts calls fetch fresh stock from server
  void invalidateProductCache() {
    _productsCacheTime = null;
  }

  /// Live update of single shop in cache (e.g. from WebSocket push)
  void updateCachedShop(Shop shop) {
    if (_cachedShops == null) {
      if (shop.isActive) {
        _cachedShops = [shop];
      }
    } else {
      _cachedShops!.removeWhere((s) => s.id == shop.id);
      if (shop.isActive) {
        _cachedShops!.add(shop);
        _cachedShops!.sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));
      }
    }
    _shopsCacheTime = DateTime.now();
    if (_cachedShops != null) {
      SharedPreferences.getInstance().then((prefs) {
        prefs.setString('cache_shops_json', jsonEncode(_cachedShops!.map((s) => s.toJson()).toList()));
      }).catchError((_) {});
    }
  }

  /// Remove shop from cache on permanent delete
  void removeCachedShop(String shopId) {
    if (_cachedShops == null) return;
    _cachedShops!.removeWhere((s) => s.id == shopId);
    _shopsCacheTime = DateTime.now();
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString('cache_shops_json', jsonEncode(_cachedShops!.map((s) => s.toJson()).toList()));
    }).catchError((_) {});
  }

  /// Invalidate shops cache so subsequent getShops calls fetch fresh list from server
  void invalidateShopCache() {
    _shopsCacheTime = null;
  }

  /// Handles incoming WebSocket events to keep RAM + Disk cache permanently fresh
  void handleWebSocketEvent(Map<String, dynamic> event) {
    final type = event['event']?.toString() ?? event['type']?.toString();
    final data = event['data'];
    if (type == 'stock_updated' && data is Map<String, dynamic>) {
      final pid = data['product_id']?.toString();
      final rawQty = data['current_stock_qty'];
      final qty = rawQty is int ? rawQty : int.tryParse(rawQty?.toString() ?? '');
      if (pid != null && qty != null) {
        updateProductStock(pid, qty);
      } else {
        _refreshProductsInBackground();
      }
    } else if ((type == 'product_updated' || type == 'product_created') && data is Map<String, dynamic>) {
      try {
        final p = Product.fromJson(data);
        updateCachedProduct(p);
      } catch (_) {}
    } else if (type == 'product_deleted' && data is Map<String, dynamic>) {
      final id = data['id']?.toString();
      if (id != null && _cachedProducts != null) {
        _cachedProducts!.removeWhere((p) => p.id == id);
        SharedPreferences.getInstance().then((prefs) {
          prefs.setString('cache_products_json', jsonEncode(_cachedProducts!.map((p) => p.toJson()).toList()));
        }).catchError((_) {});
      }
    } else if ((type == 'shop_created' || type == 'shop_updated') && data is Map<String, dynamic>) {
      try {
        final s = Shop.fromJson(data);
        updateCachedShop(s);
      } catch (_) {}
    } else if (type == 'shop_deleted' && data is Map<String, dynamic>) {
      final id = data['id']?.toString();
      if (id != null) {
        removeCachedShop(id);
      }
    } else if (type == 'tally_bill_created' && data is Map<String, dynamic>) {
      try {
        final voucher = TallySalesVoucher.fromJson(data);
        final isEligible = voucher.createdAt == null || voucher.isWithinLastDays(10);
        if (isEligible) {
          latestTallyBillNotifier.value = voucher;
          if (!voucher.isProcessed && !voucher.isCancelled && !voucher.isDeleted) {
            OfflineManager().upsertTallyVoucher(voucher);
          }
          if (_cachedTallyVouchers != null && !voucher.isProcessed && !voucher.isCancelled && !voucher.isDeleted) {
            _cachedTallyVouchers!.removeWhere((v) =>
                v.id == voucher.id ||
                v.voucherNumber.trim().toLowerCase() == voucher.voucherNumber.trim().toLowerCase());
            _cachedTallyVouchers!.insert(0, voucher);
          }
        }
      } catch (e) {
        debugPrint('[WS] Failed to parse tally_bill_created: $e');
      }
    } else if (type == 'tally_bill_processed' && data is Map<String, dynamic>) {
      final processedId = data['id']?.toString();
      final voucherNum = data['voucher_number']?.toString();
      if (latestTallyBillNotifier.value?.id == processedId ||
          latestTallyBillNotifier.value?.voucherNumber == voucherNum) {
        latestTallyBillNotifier.value = null;
      }
      _cachedTallyVouchers?.removeWhere((v) =>
          (processedId != null && v.id == processedId) ||
          (voucherNum != null && v.voucherNumber.trim().toLowerCase() == voucherNum.trim().toLowerCase()));
      OfflineManager().removeTallyVoucherLocally(voucherId: processedId, billNumber: voucherNum);
      tallyBillProcessedNotifier.value = processedId ?? voucherNum;
    } else if ((type == 'tally_bill_cancelled' || type == 'bill_cancelled') && data is Map<String, dynamic>) {
      final bNum = (data['bill_number'] ?? data['voucher_number'])?.toString().trim().toLowerCase();
      final bId = data['id']?.toString();
      if (latestTallyBillNotifier.value?.voucherNumber.trim().toLowerCase() == bNum) {
        latestTallyBillNotifier.value = null;
      }
      if (bNum != null) {
        _cachedTallyVouchers?.removeWhere((v) => v.voucherNumber.trim().toLowerCase() == bNum);
      }
      OfflineManager().removeTallyVoucherLocally(voucherId: bId, billNumber: bNum);
      tallyBillProcessedNotifier.value = bNum;
    } else if ((type == 'user_disabled' || type == 'USER_DISABLED') && data is Map<String, dynamic>) {
      final targetUserId = data['user_id']?.toString();
      final targetUsername = data['username']?.toString().toLowerCase();
      final currentUserId = _currentUser?.id.toString();
      final currentUsername = _currentUser?.username.toLowerCase();

      if ((targetUserId != null && targetUserId == currentUserId) ||
          (targetUsername != null && targetUsername == currentUsername) ||
          (targetUserId == null && targetUsername == null)) {
        triggerUserDisabled(data['message']?.toString() ?? 'Your user account has been deactivated by the administrator.');
      }
    } else if ((type == 'device_revoked' || type == 'DEVICE_REVOKED') && data is Map<String, dynamic>) {
      final targetDeviceUid = data['device_uid']?.toString();
      if (targetDeviceUid == _deviceUid || targetDeviceUid == 'ALL') {
        triggerDeviceRevoked(
          data['message']?.toString() ?? 'This device has been removed or deactivated by the administrator.',
        );
      }
    }
  }

  /// Stale-while-revalidate for products: returns instant cached if available
  Future<List<Product>> getProducts({bool forceRefresh = false}) async {
    if (!forceRefresh && _cachedProducts != null && _cachedProducts!.isNotEmpty) {
      // If cache time was invalidated (null), force re-fetch
      if (_productsCacheTime == null) {
        return await _fetchAndCacheProducts();
      }
      final age = DateTime.now().difference(_productsCacheTime!);
      if (age < const Duration(minutes: 5)) {
        return _cachedProducts!;
      }
      // Stale cache: trigger background refresh silently, return cached immediately
      _refreshProductsInBackground();
      return _cachedProducts!;
    }
    return await _fetchAndCacheProducts();
  }

  Future<List<Product>> _fetchAndCacheProducts() async {
    try {
      final res = await _authenticatedGet(
        Uri.parse('$_baseUrl/products?active_only=true'),
      );
      if (res.statusCode == 200) {
        final List list = jsonDecode(res.body);
        final prods = list.map((p) => Product.fromJson(p)).toList();
        _cachedProducts = prods;
        _productsCacheTime = DateTime.now();

        final prefs = await SharedPreferences.getInstance();
        await prefs.setString('cache_products_json', res.body);
        return prods;
      }
      if (res.statusCode == 401) {
        throw Exception('Session expired. Please log in again.');
      }
    } catch (e) {
      OfflineManager().markOffline();
      if (_cachedProducts != null && _cachedProducts!.isNotEmpty) {
        return _cachedProducts!;
      }
      if (OfflineManager().products.isNotEmpty) {
        _cachedProducts = OfflineManager().products;
        return _cachedProducts!;
      }
      return [];
    }
    return _cachedProducts ?? [];
  }

  void _refreshProductsInBackground() {
    _fetchAndCacheProducts().catchError((_) => <Product>[]);
  }

  /// Stale-while-revalidate for shops: returns instant cached if available
  Future<List<Shop>> getShops({bool forceRefresh = false}) async {
    if (!forceRefresh && _cachedShops != null && _cachedShops!.isNotEmpty) {
      if (_shopsCacheTime == null) {
        return await _fetchAndCacheShops();
      }
      final age = DateTime.now().difference(_shopsCacheTime!);
      if (age < const Duration(minutes: 5)) {
        return _cachedShops!;
      }
      _refreshShopsInBackground();
      return _cachedShops!;
    }
    return await _fetchAndCacheShops();
  }

  Future<List<Shop>> _fetchAndCacheShops() async {
    try {
      final res = await _authenticatedGet(
        Uri.parse('$_baseUrl/shops?active_only=true'),
      );
      if (res.statusCode == 200) {
        final List list = jsonDecode(res.body);
        final shops = list.map((s) => Shop.fromJson(s)).toList();
        _cachedShops = shops;
        _shopsCacheTime = DateTime.now();

        final prefs = await SharedPreferences.getInstance();
        await prefs.setString('cache_shops_json', res.body);
        return shops;
      }
      if (res.statusCode == 401) {
        throw Exception('Session expired. Please log in again.');
      }
    } catch (e) {
      OfflineManager().markOffline();
      if (_cachedShops != null && _cachedShops!.isNotEmpty) {
        return _cachedShops!;
      }
      if (OfflineManager().shops.isNotEmpty) {
        _cachedShops = OfflineManager().shops;
        return _cachedShops!;
      }
      return [];
    }
    return _cachedShops ?? [];
  }

  void _refreshShopsInBackground() {
    _fetchAndCacheShops().catchError((_) => <Shop>[]);
  }

  Future<Shop> createShop({
    required String name,
    String? city,
    String? phone,
    bool allowOfflineFallback = true,
  }) async {
    final cleanName = name.trim().toUpperCase();
    final cleanCity = city?.trim() ?? '';
    final cleanPhone = phone?.trim();

    if (allowOfflineFallback && !OfflineManager().isOnline) {
      return _createShopOffline(name: cleanName, city: cleanCity, phone: cleanPhone);
    }

    final payload = {
      'name': cleanName,
      if (cleanCity.isNotEmpty) 'city': cleanCity,
      if (cleanPhone != null && cleanPhone.isNotEmpty) 'phone': cleanPhone,
    };
    try {
      final res = await _authenticatedPost(
        Uri.parse('$_baseUrl/shops'),
        body: jsonEncode(payload),
      );
      if (res.statusCode == 201) {
        final data = jsonDecode(res.body);
        final newShop = Shop.fromJson(data);
        updateCachedShop(newShop);
        OfflineManager().updateShop(newShop);
        return newShop;
      }
      try {
        final body = jsonDecode(res.body);
        throw Exception(body['detail'] ?? 'Failed to create shop');
      } catch (e) {
        if (e is Exception && !e.toString().contains('FormatException')) {
          rethrow;
        }
        throw Exception('Server error (${res.statusCode}): Failed to create shop');
      }
    } catch (e) {
      final errStr = e.toString();
      if (allowOfflineFallback && (errStr.contains('TimeoutException') ||
          errStr.contains('SocketException') ||
          errStr.contains('ClientException') ||
          errStr.contains('HandshakeException') ||
          errStr.contains('Connection refused') ||
          errStr.contains('Connection reset') ||
          errStr.contains('Network is unreachable') ||
          errStr.contains('Failed host lookup'))) {
        OfflineManager().markOffline();
        return _createShopOffline(name: cleanName, city: cleanCity, phone: cleanPhone);
      }
      rethrow;
    }
  }

  Future<Shop> _createShopOffline({
    required String name,
    String city = '',
    String? phone,
  }) async {
    final tempId = 'offline_shop_${const Uuid().v4()}';
    final newShop = Shop(
      id: tempId,
      name: name.trim().toUpperCase(),
      city: city,
      phone: phone,
      isActive: true,
    );

    updateCachedShop(newShop);
    OfflineManager().updateShop(newShop);

    await OfflineQueueService().enqueueShop(QueuedShop(
      tempId: tempId,
      name: name,
      city: city,
      phone: phone,
      createdAt: DateTime.now(),
    ));

    return newShop;
  }

  static final List<Category> _defaultApplianceCategories = [
    Category(id: 'cat_ac', name: 'Air Conditioner', hasDualSerial: true),
    Category(id: 'cat_ref', name: 'Refrigerator', hasDualSerial: false),
    Category(id: 'cat_wm', name: 'Washing Machine', hasDualSerial: false),
    Category(id: 'cat_tv', name: 'LED TV', hasDualSerial: false),
    Category(id: 'cat_mw', name: 'Microwave Oven', hasDualSerial: false),
    Category(id: 'cat_cooler', name: 'Air Cooler', hasDualSerial: false),
  ];

  // --- CATEGORIES & PRODUCTS CREATION ---
  Future<List<Category>> getCategories({bool forceRefresh = false}) async {
    // 1. Fast cache return if fresh
    if (!forceRefresh && _cachedCategories != null && _cachedCategories!.isNotEmpty) {
      if (_categoriesCacheTime != null &&
          DateTime.now().difference(_categoriesCacheTime!) < const Duration(minutes: 5)) {
        return _cachedCategories!;
      }
    }

    // 2. If offline, return memory or disk cache
    if (!OfflineManager().isOnline) {
      if (_cachedCategories != null && _cachedCategories!.isNotEmpty) {
        return _cachedCategories!;
      }
      if (OfflineManager().categories.isNotEmpty) {
        _cachedCategories = List.from(OfflineManager().categories);
        return _cachedCategories!;
      }
      return _defaultApplianceCategories;
    }

    // 3. Online fetch
    try {
      final res = await _authenticatedGet(Uri.parse('$_baseUrl/categories?active_only=true'));
      if (res.statusCode == 200) {
        final List list = jsonDecode(res.body);
        final cats = list.map((c) => Category.fromJson(c)).toList();
        _cachedCategories = cats;
        _categoriesCacheTime = DateTime.now();

        for (final c in cats) {
          OfflineManager().updateCategory(c);
        }

        try {
          final prefs = await SharedPreferences.getInstance();
          await prefs.setString('cache_categories_json', res.body);
        } catch (_) {}

        return cats;
      }
    } catch (_) {}

    // Fallback on network failure
    if (_cachedCategories != null && _cachedCategories!.isNotEmpty) {
      return _cachedCategories!;
    }
    if (OfflineManager().categories.isNotEmpty) {
      _cachedCategories = List.from(OfflineManager().categories);
      return _cachedCategories!;
    }
    return _defaultApplianceCategories;
  }

  Future<List<String>> getBrands() async {
    if (OfflineManager().isOnline) {
      try {
        final res = await _authenticatedGet(Uri.parse('$_baseUrl/products/brands'));
        if (res.statusCode == 200) {
          final list = jsonDecode(res.body) as List;
          final brands = list.map((e) => e.toString().trim()).where((e) => e.isNotEmpty).toList();
          if (brands.isNotEmpty) return brands;
        }
      } catch (_) {}
    }

    // Fallback: extract distinct brands from active products list in memory/cache
    try {
      final products = await getProducts();
      final brandSet = <String>{};
      for (final p in products) {
        final b = p.brand.trim();
        if (b.isNotEmpty) brandSet.add(b);
      }
      for (final p in OfflineManager().products) {
        final b = p.brand.trim();
        if (b.isNotEmpty) brandSet.add(b);
      }
      final sorted = brandSet.toList()..sort((a, b) => a.toLowerCase().compareTo(b.toLowerCase()));
      return sorted;
    } catch (_) {}
    return [];
  }

  Future<Category> createCategory({
    required String name,
    bool hasDualSerial = false,
    bool allowOfflineFallback = true,
  }) async {
    final cleanName = name.trim().toUpperCase();
    if (allowOfflineFallback && !OfflineManager().isOnline) {
      return _createCategoryOffline(cleanName, hasDualSerial);
    }
    try {
      final payload = {
        'name': cleanName,
        'has_dual_serial': hasDualSerial,
      };
      final res = await _authenticatedPost(
        Uri.parse('$_baseUrl/categories'),
        body: jsonEncode(payload),
      );
      if (res.statusCode == 201) {
        final data = jsonDecode(res.body);
        final cat = Category.fromJson(data);
        updateCachedCategory(cat);
        OfflineManager().updateCategory(cat);
        return cat;
      }
      final body = jsonDecode(res.body);
      throw Exception(body['detail'] ?? 'Failed to create category');
    } catch (e) {
      final errStr = e.toString();
      if (allowOfflineFallback && (errStr.contains('TimeoutException') ||
          errStr.contains('SocketException') ||
          errStr.contains('ClientException') ||
          errStr.contains('HandshakeException') ||
          errStr.contains('Connection refused') ||
          errStr.contains('Connection reset') ||
          errStr.contains('Network is unreachable') ||
          errStr.contains('Failed host lookup'))) {
        OfflineManager().markOffline();
        return _createCategoryOffline(cleanName, hasDualSerial);
      }
      rethrow;
    }
  }

  Future<Category> _createCategoryOffline(String name, bool hasDualSerial) async {
    final tempId = 'offline_cat_${const Uuid().v4()}';
    final cat = Category(
      id: tempId,
      name: name,
      hasDualSerial: hasDualSerial,
      isActive: true,
      productCount: 0,
    );
    updateCachedCategory(cat);
    OfflineManager().updateCategory(cat);
    await OfflineQueueService().enqueueCategory(QueuedCategory(
      tempId: tempId,
      name: name,
      hasDualSerial: hasDualSerial,
      createdAt: DateTime.now(),
    ));
    return cat;
  }

  Future<Product> createProduct({
    String? brand,
    required String model,
    String? categoryId,
    String? name,
    String? sku,
    String? sizeCapacity,
    String unit = 'piece',
    bool serialNumberRequired = true,
    String? description,
    int openingStockQty = 0,
    bool? hasDualSerial,
    bool allowOfflineFallback = true,
  }) async {
    final cleanBrand = (brand ?? '').trim().toUpperCase();
    final cleanModel = model.trim().toUpperCase();
    final cleanCategoryId = (categoryId ?? '').trim();
    final autoName = (name != null && name.trim().isNotEmpty)
        ? name.trim().toUpperCase()
        : (cleanBrand.isEmpty || cleanBrand == 'PENDING' ? cleanModel : '$cleanBrand $cleanModel');

    final payload = {
      'name': autoName,
      if (cleanBrand.isNotEmpty) 'brand': cleanBrand,
      'model': cleanModel,
      if (cleanCategoryId.isNotEmpty && !cleanCategoryId.startsWith('offline_default_'))
        'category_id': cleanCategoryId,
      if (sku != null && sku.trim().isNotEmpty) 'sku': sku.trim(),
      if (sizeCapacity != null && sizeCapacity.trim().isNotEmpty) 'size_capacity': sizeCapacity.trim(),
      'unit': unit,
      'serial_number_required': serialNumberRequired,
      if (description != null && description.trim().isNotEmpty) 'description': description.trim(),
      'opening_stock_qty': openingStockQty,
      'has_dual_serial': ?hasDualSerial,
    };

    // If device is offline or category is an offline-created category, create offline directly
    if (allowOfflineFallback && (!OfflineManager().isOnline || cleanCategoryId.startsWith('offline_'))) {
      return _createProductOffline(
        brand: cleanBrand.isEmpty ? 'PENDING' : cleanBrand,
        model: cleanModel,
        categoryId: cleanCategoryId,
        name: autoName,
        sku: sku,
        sizeCapacity: sizeCapacity,
        unit: unit,
        serialNumberRequired: serialNumberRequired,
        description: description,
        openingStockQty: openingStockQty,
        hasDualSerial: hasDualSerial,
      );
    }

    try {
      final res = await _authenticatedPost(
        Uri.parse('$_baseUrl/products'),
        body: jsonEncode(payload),
      );

      if (res.statusCode == 201) {
        final data = jsonDecode(res.body);
        final newProd = Product.fromJson(data);
        updateCachedProduct(newProd);
        OfflineManager().updateProduct(newProd);
        if (cleanCategoryId.isNotEmpty && newProd.categoryId != cleanCategoryId) {
          _cachedCategories = null;
        }
        return newProd;
      }

      final body = jsonDecode(res.body);
      throw Exception(body['detail'] ?? 'Failed to create product model');
    } catch (e) {
      final errStr = e.toString();
      // On network failure, create locally and queue for background sync
      if (allowOfflineFallback && (errStr.contains('TimeoutException') ||
          errStr.contains('SocketException') ||
          errStr.contains('ClientException') ||
          errStr.contains('HandshakeException') ||
          errStr.contains('Connection refused') ||
          errStr.contains('Connection reset') ||
          errStr.contains('Network is unreachable') ||
          errStr.contains('Failed host lookup'))) {
        OfflineManager().markOffline();
        return _createProductOffline(
          brand: cleanBrand.isEmpty ? 'PENDING' : cleanBrand,
          model: cleanModel,
          categoryId: cleanCategoryId,
          name: autoName,
          sku: sku,
          sizeCapacity: sizeCapacity,
          unit: unit,
          serialNumberRequired: serialNumberRequired,
          description: description,
          openingStockQty: openingStockQty,
          hasDualSerial: hasDualSerial,
        );
      }
      rethrow;
    }
  }

  Future<Product> _createProductOffline({
    required String brand,
    required String model,
    String? categoryId,
    required String name,
    String? sku,
    String? sizeCapacity,
    String unit = 'piece',
    bool serialNumberRequired = true,
    String? description,
    int openingStockQty = 0,
    bool? hasDualSerial,
  }) async {
    final tempId = 'offline_prod_${const Uuid().v4()}';
    final effectiveCatId = (categoryId != null && categoryId.isNotEmpty)
        ? categoryId
        : (hasDualSerial == true ? 'offline_default_dual' : 'offline_default_single');
    final defaultCatName = hasDualSerial == true ? 'General' : 'General Appliances';
    final cat = OfflineManager().getCategoryById(effectiveCatId) ??
        _cachedCategories?.firstWhere(
          (c) => c.id == effectiveCatId,
          orElse: () => Category(id: effectiveCatId, name: defaultCatName, hasDualSerial: hasDualSerial ?? false),
        );

    final newProd = Product(
      id: tempId,
      name: name,
      sku: sku,
      categoryId: effectiveCatId,
      categoryName: cat?.name ?? defaultCatName,
      hasDualSerial: hasDualSerial ?? cat?.hasDualSerial ?? false,
      brand: brand.trim().isEmpty ? 'PENDING' : brand.trim().toUpperCase(),
      model: model.trim().toUpperCase(),
      sizeCapacity: sizeCapacity,
      unit: unit,
      serialNumberRequired: serialNumberRequired,
      currentStockQty: openingStockQty,
      outOfStockReminder: false,
    );

    updateCachedProduct(newProd);
    OfflineManager().updateProduct(newProd);

    await OfflineQueueService().enqueueProduct(QueuedProduct(
      tempId: tempId,
      brand: brand.trim().isEmpty ? 'PENDING' : brand,
      model: model,
      categoryId: effectiveCatId,
      categoryName: cat?.name ?? defaultCatName,
      name: name,
      sku: sku,
      sizeCapacity: sizeCapacity,
      unit: unit,
      serialNumberRequired: serialNumberRequired,
      description: description,
      openingStockQty: openingStockQty,
      hasDualSerial: hasDualSerial,
      createdAt: DateTime.now(),
    ));

    return newProd;
  }

  // --- INWARD API ---
  Future<Map<String, dynamic>> validateInwardSerial(
    String? productId,
    String serialNumber, {
    String inwardType = 'stock_in',
  }) async {
    final cleanSerial = serialNumber.trim().toUpperCase();
    if (cleanSerial.isEmpty) {
      return {'is_valid': false, 'already_exists': false, 'message': 'Empty serial'};
    }

    final cacheKey = '${productId ?? ""}:$cleanSerial:$inwardType';

    // 1. Instant RAM Cache check (0ms)
    final cached = _inwardSerialValidateCache[cacheKey];
    if (cached != null) {
      return cached;
    }

    // 2. In-flight request deduplication
    if (_inFlightInwardChecks.containsKey(cacheKey)) {
      return await _inFlightInwardChecks[cacheKey]!;
    }

    // 3. If offline or product is offline-created, validate offline directly!
    if (!OfflineManager().isOnline || (productId != null && productId.startsWith('offline_'))) {
      final off = OfflineManager().validateInwardSerialOffline(productId, cleanSerial, inwardType: inwardType);
      _inwardSerialValidateCache[cacheKey] = off;
      return off;
    }

    // 4. Quick OfflineManager check: if stock_in and already known in local inventory as available
    final offlineEntry = OfflineManager().serials[cleanSerial];
    if (inwardType == 'stock_in' && offlineEntry != null && offlineEntry['st'] == 'available') {
      final off = OfflineManager().validateInwardSerialOffline(productId, cleanSerial, inwardType: inwardType);
      _inwardSerialValidateCache[cacheKey] = off;
      return off;
    }

    // 5. Query server with fast 2.5s timeout
    final future = _fetchInwardSerialFromServer(productId, cleanSerial, inwardType, cacheKey);
    _inFlightInwardChecks[cacheKey] = future;
    try {
      final res = await future;
      return res;
    } finally {
      _inFlightInwardChecks.remove(cacheKey);
    }
  }

  Future<Map<String, dynamic>> _fetchInwardSerialFromServer(
    String? productId,
    String cleanSerial,
    String inwardType,
    String cacheKey,
  ) async {
    final queryParams = <String, String>{
      'serial_number': cleanSerial,
      'inward_type': inwardType,
    };
    if (productId != null && productId.isNotEmpty) {
      queryParams['product_id'] = productId;
    }

    try {
      final uri = Uri.parse('$_baseUrl/inward/validate-serial').replace(queryParameters: queryParams);
      final res = await _client.get(uri, headers: _headers()).timeout(const Duration(milliseconds: 2500));

      if (res.statusCode == 200) {
        final data = jsonDecode(res.body) as Map<String, dynamic>;
        _inwardSerialValidateCache[cacheKey] = data;
        OfflineManager().markOnline();
        OfflineManager().updateSerialFromValidateInward(cleanSerial, data, inwardType: inwardType);
        return data;
      } else {
        String msg = 'Validation error';
        try {
          final err = jsonDecode(res.body);
          msg = err['detail'] ?? msg;
        } catch (_) {}
        throw Exception(msg);
      }
    } catch (e) {
      final errStr = e.toString();
      if (!errStr.contains('TimeoutException') &&
          !errStr.contains('SocketException') &&
          !errStr.contains('ClientException') &&
          !errStr.contains('HandshakeException') &&
          !errStr.contains('Connection refused') &&
          !errStr.contains('Connection reset') &&
          !errStr.contains('Network is unreachable')) {
        rethrow;
      }

      _resetClient();
      OfflineManager().markOffline();
      final offlineResult = OfflineManager().validateInwardSerialOffline(productId, cleanSerial, inwardType: inwardType);
      _inwardSerialValidateCache[cacheKey] = offlineResult;
      return offlineResult;
    }
  }

  String _formatLocalYmd(DateTime dt) {
    final local = dt.toLocal();
    final m = local.month.toString().padLeft(2, '0');
    final d = local.day.toString().padLeft(2, '0');
    return '${local.year}-$m-$d';
  }

  Future<Map<String, dynamic>> submitInwardBatch({
    required String productId,
    required List<String> serialNumbers,
    String inwardType = 'stock_in',
    Map<String, String>? unitTypes,
    String? remarks,
    String? clientRequestId,
    String? transactionDate,
    DateTime? createdAt,
  }) async {
    clearSerialCheckCache();
    final res = await _authenticatedPost(
      Uri.parse('$_baseUrl/inward/batch'),
      body: jsonEncode({
        'product_id': productId,
        'inward_type': inwardType,
        'serials': serialNumbers,
        'serial_numbers': serialNumbers,
        'unit_types': unitTypes,
        'remarks': remarks,
        'client_request_id': ?clientRequestId,
        if (transactionDate != null && transactionDate.isNotEmpty)
          'transaction_date': transactionDate
        else if (createdAt != null)
          'transaction_date': _formatLocalYmd(createdAt),
        if (createdAt != null) 'created_at': createdAt.toUtc().toIso8601String(),
      }),
    );

    if (res.statusCode == 200 || res.statusCode == 201) {
      invalidateProductCache();
      invalidateBillsCache();
      _refreshProductsInBackground();
      return jsonDecode(res.body);
    } else {
      String msg = 'Inward submission failed';
      try {
        final err = jsonDecode(res.body);
        msg = err['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Map<String, dynamic>> submitInwardMultiBatch({
    required List<Map<String, dynamic>> items,
    String? invoiceReference,
    String? remarks,
    String? clientRequestId,
    String? transactionDate,
    DateTime? createdAt,
  }) async {
    clearSerialCheckCache();
    final res = await _authenticatedPost(
      Uri.parse('$_baseUrl/inward/multi-batch'),
      body: jsonEncode({
        'items': items,
        'invoice_reference': invoiceReference,
        'remarks': remarks,
        'client_request_id': ?clientRequestId,
        if (transactionDate != null && transactionDate.isNotEmpty)
          'transaction_date': transactionDate
        else if (createdAt != null)
          'transaction_date': _formatLocalYmd(createdAt),
        if (createdAt != null) 'created_at': createdAt.toUtc().toIso8601String(),
      }),
    );

    if (res.statusCode == 200 || res.statusCode == 201) {
      invalidateProductCache();
      invalidateBillsCache();
      _refreshProductsInBackground();
      return jsonDecode(res.body);
    } else {
      String msg = 'Inward submission failed';
      try {
        final err = jsonDecode(res.body);
        msg = err['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  // --- OUTWARD API ---
  Future<Map<String, dynamic>> checkOutwardSerial(
    String? productId,
    String serialNumber,
  ) async {
    final cleanSerial = serialNumber.trim().toUpperCase();
    if (cleanSerial.isEmpty) {
      return {'is_blocked': true, 'message': 'Empty serial'};
    }

    final cacheKey = '${productId ?? ""}:$cleanSerial';

    // 1. Instant RAM Cache check (0ms)
    final cached = _outwardSerialCheckCache[cacheKey];
    if (cached != null) {
      return cached;
    }

    // 2. In-flight request deduplication
    if (_inFlightOutwardChecks.containsKey(cacheKey)) {
      return await _inFlightOutwardChecks[cacheKey]!;
    }

    // 3. If offline or product is offline-created, check offline directly!
    if (!OfflineManager().isOnline || (productId != null && productId.startsWith('offline_'))) {
      final off = OfflineManager().checkOutwardSerialOffline(productId, cleanSerial);
      _outwardSerialCheckCache[cacheKey] = off;
      return off;
    }

    // 4. Fast-path check from local OfflineManager: if known already dispatched, reject instantly
    final offlineEntry = OfflineManager().serials[cleanSerial];
    if (offlineEntry != null) {
      final bool isDispatched = offlineEntry['d'] == true || offlineEntry['st'] == 'dispatched';
      if (isDispatched) {
        final off = OfflineManager().checkOutwardSerialOffline(productId, cleanSerial);
        _outwardSerialCheckCache[cacheKey] = off;
        return off;
      }
    }

    // 5. Query server with fast 2.5s timeout
    final future = _fetchOutwardSerialFromServer(productId, cleanSerial, cacheKey);
    _inFlightOutwardChecks[cacheKey] = future;
    try {
      final res = await future;
      return res;
    } finally {
      _inFlightOutwardChecks.remove(cacheKey);
    }
  }

  Future<Map<String, dynamic>> _fetchOutwardSerialFromServer(
    String? productId,
    String cleanSerial,
    String cacheKey,
  ) async {
    final queryParams = <String, String>{
      'serial_number': cleanSerial,
    };
    if (productId != null && productId.isNotEmpty) {
      final isUuid = RegExp(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$').hasMatch(productId.trim());
      if (isUuid) {
        queryParams['product_id'] = productId.trim();
      }
    }

    try {
      final uri = Uri.parse('$_baseUrl/outward/check-serial').replace(queryParameters: queryParams);
      final res = await _client.get(uri, headers: _headers()).timeout(const Duration(milliseconds: 2500));

      if (res.statusCode == 200) {
        final data = jsonDecode(res.body) as Map<String, dynamic>;
        _outwardSerialCheckCache[cacheKey] = data;
        OfflineManager().markOnline();
        OfflineManager().updateSerialFromCheckOutward(cleanSerial, data);
        return data;
      } else {
        String msg = 'Serial check failed';
        try {
          final err = jsonDecode(res.body);
          if (err['detail'] is String) {
            msg = err['detail'];
          } else if (err['detail'] is List && (err['detail'] as List).isNotEmpty) {
            final first = (err['detail'] as List).first;
            msg = first is Map ? (first['msg'] ?? msg) : first.toString();
          }
        } catch (_) {}
        throw Exception(msg);
      }
    } catch (e) {
      final errStr = e.toString();
      if (!errStr.contains('TimeoutException') &&
          !errStr.contains('SocketException') &&
          !errStr.contains('ClientException') &&
          !errStr.contains('HandshakeException') &&
          !errStr.contains('Connection refused') &&
          !errStr.contains('Connection reset') &&
          !errStr.contains('Network is unreachable')) {
        rethrow;
      }

      _resetClient();
      OfflineManager().markOffline();
      final offlineResult = OfflineManager().checkOutwardSerialOffline(productId, cleanSerial);
      _outwardSerialCheckCache[cacheKey] = offlineResult;
      return offlineResult;
    }
  }

  Future<Map<String, dynamic>> checkDeliveryReference(
    String shopId,
    String reference,
  ) async {
    if (reference.trim().isEmpty) {
      return {'is_duplicate_today': false};
    }
    final isUuid = RegExp(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$').hasMatch(shopId.trim());
    if (!isUuid) {
      return {'is_duplicate_today': false};
    }
    final res = await _authenticatedGet(
      Uri.parse(
        '$_baseUrl/outward/check-reference?shop_id=$shopId&reference=${Uri.encodeComponent(reference.trim())}',
      ),
    );

    if (res.statusCode == 200) {
      return jsonDecode(res.body);
    }
    return {'is_duplicate_today': false};
  }

  Future<Map<String, dynamic>> submitOutwardBatch({
    required String shopId,
    required String productId,
    required List<String> serialNumbers,
    Map<String, String>? unitTypes,
    String? billNumber,
    String? deliveryReference,
    String? remarks,
    String? clientRequestId,
    String? tallyVoucherId,
    String? transactionDate,
    DateTime? createdAt,
  }) async {
    clearSerialCheckCache();
    final res = await _authenticatedPost(
      Uri.parse('$_baseUrl/outward/batch'),
      body: jsonEncode({
        'shop_id': shopId,
        'product_id': productId,
        'serials': serialNumbers.map((s) => {
          'serial_number': s,
          'confirmed_warning': true,
          if (unitTypes != null && unitTypes.containsKey(s)) 'unit_type': unitTypes[s],
        }).toList(),
        'serial_numbers': serialNumbers,
        'unit_types': unitTypes,
        'bill_number': billNumber?.trim().isEmpty == true ? null : billNumber?.trim(),
        'delivery_reference': deliveryReference?.trim().isEmpty == true ? null : deliveryReference?.trim(),
        'remarks': remarks,
        'client_request_id': ?clientRequestId,
        if (tallyVoucherId != null && tallyVoucherId.isNotEmpty) 'tally_voucher_id': tallyVoucherId,
        if (transactionDate != null && transactionDate.isNotEmpty)
          'transaction_date': transactionDate
        else if (createdAt != null)
          'transaction_date': _formatLocalYmd(createdAt),
        if (createdAt != null) 'created_at': createdAt.toUtc().toIso8601String(),
      }),
    );

    if (res.statusCode == 200 || res.statusCode == 201) {
      invalidateProductCache();
      invalidateBillsCache();
      _refreshProductsInBackground();
      if (tallyVoucherId != null) {
        tallyBillProcessedNotifier.value = tallyVoucherId;
      } else if (billNumber != null && billNumber.trim().isNotEmpty) {
        tallyBillProcessedNotifier.value = billNumber.trim();
      }
      return jsonDecode(res.body);
    } else {
      String msg = 'Outward dispatch failed';
      try {
        final err = jsonDecode(res.body);
        msg = err['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Map<String, dynamic>> submitOutwardMultiBatch({
    required String shopId,
    required List<Map<String, dynamic>> items,
    String? billNumber,
    String? deliveryReference,
    String? remarks,
    String? clientRequestId,
    String? tallyVoucherId,
    String? transactionDate,
    DateTime? createdAt,
  }) async {
    clearSerialCheckCache();
    final res = await _authenticatedPost(
      Uri.parse('$_baseUrl/outward/multi-batch'),
      body: jsonEncode({
        'shop_id': shopId,
        'items': items,
        'bill_number': billNumber?.trim().isEmpty == true ? null : billNumber?.trim(),
        'delivery_reference': deliveryReference?.trim().isEmpty == true ? null : deliveryReference?.trim(),
        'remarks': remarks?.trim().isEmpty == true ? null : remarks?.trim(),
        'client_request_id': ?clientRequestId,
        if (tallyVoucherId != null && tallyVoucherId.isNotEmpty) 'tally_voucher_id': tallyVoucherId,
        if (transactionDate != null && transactionDate.isNotEmpty)
          'transaction_date': transactionDate
        else if (createdAt != null)
          'transaction_date': _formatLocalYmd(createdAt),
        if (createdAt != null) 'created_at': createdAt.toUtc().toIso8601String(),
      }),
    );

    if (res.statusCode == 200 || res.statusCode == 201) {
      invalidateProductCache();
      invalidateBillsCache();
      _refreshProductsInBackground();
      if (tallyVoucherId != null) {
        tallyBillProcessedNotifier.value = tallyVoucherId;
      } else if (billNumber != null && billNumber.trim().isNotEmpty) {
        tallyBillProcessedNotifier.value = billNumber.trim();
      }
      return jsonDecode(res.body);
    } else {
      String msg = 'Outward dispatch failed';
      try {
        final err = jsonDecode(res.body);
        msg = err['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  // --- SERIAL LOOKUP ---
  Future<SerialLookupDetail> lookupSerial(String serialNumber) async {
    final cleanSerial = serialNumber.trim();
    if (cleanSerial.isEmpty) {
      throw Exception('Serial number cannot be empty');
    }

    // Network is #1 priority! Try live server query with 3-second timeout before falling back to offline cache
    try {
      final uri = Uri.parse(
        '$_baseUrl/serials/lookup?serial_number=${Uri.encodeComponent(cleanSerial)}',
      );
      http.Response res;
      try {
        res = await _client.get(uri, headers: _headers()).timeout(const Duration(milliseconds: 3000));
      } catch (e) {
        if (_isTransientNetworkError(e)) {
          _resetClient();
          await Future.delayed(const Duration(milliseconds: 200));
          res = await _client.get(uri, headers: _headers()).timeout(const Duration(milliseconds: 2500));
        } else {
          rethrow;
        }
      }

      if (res.statusCode == 200) {
        OfflineManager().markOnline();
        return SerialLookupDetail.fromJson(jsonDecode(res.body));
      } else if (res.statusCode == 404) {
        OfflineManager().removeSerial(cleanSerial);
        String msg = 'Serial number "$cleanSerial" not found in system.';
        try {
          final err = jsonDecode(res.body);
          msg = err['detail'] ?? msg;
        } catch (_) {}
        throw Exception(msg);
      } else {
        String msg = 'Serial lookup failed';
        try {
          final err = jsonDecode(res.body);
          msg = err['detail'] ?? msg;
        } catch (_) {}
        throw Exception(msg);
      }
    } catch (e) {
      if (e is Exception && e.toString().contains('not found in system')) {
        rethrow;
      }
      final errStr = e.toString();
      if (!errStr.contains('TimeoutException') &&
          !errStr.contains('SocketException') &&
          !errStr.contains('ClientException') &&
          !errStr.contains('HandshakeException') &&
          !errStr.contains('Connection refused') &&
          !errStr.contains('Connection reset') &&
          !errStr.contains('Network is unreachable')) {
        rethrow;
      }

      // Network is not available or server offline after checking for several seconds -> fallback to offline cache
      OfflineManager().markOffline();
      return OfflineManager().lookupSerialOffline(cleanSerial);
    }
  }

  // --- BILL LOOKUP ---
  Future<List<BillListItem>> listBills({String? search, int limit = 50, bool forceRefresh = false}) async {
    final isUnfiltered = search == null || search.trim().isEmpty;
    if (isUnfiltered && !forceRefresh && _cachedBills != null && _cachedBills!.isNotEmpty) {
      final age = _billsCacheTime != null ? DateTime.now().difference(_billsCacheTime!) : Duration.zero;
      if (age < const Duration(minutes: 5)) {
        return _cachedBills!;
      }
    }

    final uri = Uri.parse('$_baseUrl/outward/bills').replace(queryParameters: {
      if (search != null && search.trim().isNotEmpty) 'search': search.trim(),
      'limit': limit.toString(),
    });
    final res = await _authenticatedGet(uri);
    if (res.statusCode == 200) {
      final List<dynamic> data = jsonDecode(res.body);
      final bills = data.map((j) => BillListItem.fromJson(j as Map<String, dynamic>)).toList();
      if (isUnfiltered) {
        _cachedBills = bills;
        _billsCacheTime = DateTime.now();
      }
      return bills;
    } else {
      if (isUnfiltered && _cachedBills != null) return _cachedBills!;
      throw Exception('Failed to load bills');
    }
  }

  Future<BillDetail> getBillDetail(String billNumber, {bool? isCancelled}) async {
    final uri = Uri.parse(
      '$_baseUrl/outward/bills/${Uri.encodeComponent(billNumber)}',
    ).replace(queryParameters: {
      if (isCancelled != null) 'cancelled': isCancelled.toString(),
    });
    final res = await _authenticatedGet(uri);
    if (res.statusCode == 200) {
      return BillDetail.fromJson(jsonDecode(res.body));
    } else {
      String msg = 'Bill not found';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  // --- TAILSCALE OFFICE PRINT SERVER ---

  Future<Map<String, dynamic>> getOfficePrinters() async {
    final uri = Uri.parse('$_baseUrl/print/printers');
    final res = await _authenticatedGet(uri);
    if (res.statusCode == 200) {
      return jsonDecode(res.body) as Map<String, dynamic>;
    } else {
      String msg = 'Failed to load printers from Office PC';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Map<String, dynamic>> printBill({
    required String billNumber,
    String? printerName,
    bool? isCancelled,
    bool dryRun = false,
  }) async {
    final uri = Uri.parse('$_baseUrl/print/bill');
    final payload = <String, dynamic>{
      'bill_number': billNumber.trim(),
      'dry_run': dryRun,
      'is_cancelled': ?isCancelled,
    };
    if (printerName != null && printerName.isNotEmpty) {
      payload['printer_name'] = printerName;
    }

    final res = await _authenticatedPost(uri, body: jsonEncode(payload));
    if (res.statusCode == 200) {
      return jsonDecode(res.body) as Map<String, dynamic>;
    } else {
      String msg = 'Failed to print bill on Office PC';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Map<String, dynamic>> printGodownReport({
    required String reportType,
    String? printerName,
    String? categoryId,
    String? shopId,
    String? productId,
    String? dateFrom,
    String? dateTo,
    String? inwardType,
    bool? isMatched,
    bool dryRun = false,
  }) async {
    final uri = Uri.parse('$_baseUrl/print/godown-report');
    final payload = <String, dynamic>{
      'report_type': reportType,
      'dry_run': dryRun,
    };
    if (printerName != null && printerName.isNotEmpty) payload['printer_name'] = printerName;
    if (categoryId != null) payload['category_id'] = categoryId;
    if (shopId != null) payload['shop_id'] = shopId;
    if (productId != null) payload['product_id'] = productId;
    if (dateFrom != null) payload['date_from'] = dateFrom;
    if (dateTo != null) payload['date_to'] = dateTo;
    if (inwardType != null && inwardType.isNotEmpty) payload['inward_type'] = inwardType;
    if (isMatched != null) payload['is_matched'] = isMatched;

    final res = await _authenticatedPost(uri, body: jsonEncode(payload));
    if (res.statusCode == 200) {
      return jsonDecode(res.body) as Map<String, dynamic>;
    } else {
      String msg = 'Failed to print Godown Report on Office PC';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Uint8List> previewGodownReport({
    required String reportType,
    String? categoryId,
    String? shopId,
    String? productId,
    String? dateFrom,
    String? dateTo,
    String? inwardType,
    bool? isMatched,
  }) async {
    final uri = Uri.parse('$_baseUrl/print/godown-report/preview');
    final payload = <String, dynamic>{
      'report_type': reportType,
    };
    if (categoryId != null) payload['category_id'] = categoryId;
    if (shopId != null) payload['shop_id'] = shopId;
    if (productId != null) payload['product_id'] = productId;
    if (dateFrom != null) payload['date_from'] = dateFrom;
    if (dateTo != null) payload['date_to'] = dateTo;
    if (inwardType != null && inwardType.isNotEmpty) payload['inward_type'] = inwardType;
    if (isMatched != null) payload['is_matched'] = isMatched;

    final res = await _authenticatedPost(uri, body: jsonEncode(payload));
    if (res.statusCode == 200) {
      return res.bodyBytes;
    } else {
      String msg = 'Failed to generate A4 print preview';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Map<String, dynamic>> printRawPdf({
    required List<int> pdfBytes,
    String? printerName,
    String? jobName,
    bool dryRun = false,
  }) async {
    final uri = Uri.parse('$_baseUrl/print/raw-pdf');
    final payload = <String, dynamic>{
      'pdf_base64': base64Encode(pdfBytes),
      'dry_run': dryRun,
    };
    if (printerName != null && printerName.isNotEmpty) payload['printer_name'] = printerName;
    if (jobName != null) payload['job_name'] = jobName;

    final res = await _authenticatedPost(uri, body: jsonEncode(payload));
    if (res.statusCode == 200) {
      return jsonDecode(res.body) as Map<String, dynamic>;
    } else {
      String msg = 'Failed to print document on Office PC';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Map<String, dynamic>> printTestSlip({String? printerName, bool dryRun = false}) async {
    final uri = Uri.parse('$_baseUrl/print/test');
    final payload = <String, dynamic>{
      if (printerName != null && printerName.isNotEmpty) 'printer_name': printerName,
      'dry_run': dryRun,
    };

    final res = await _authenticatedPost(uri, body: jsonEncode(payload));
    if (res.statusCode == 200) {
      return jsonDecode(res.body) as Map<String, dynamic>;
    } else {
      String msg = 'Test print failed on Office PC';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  // --- TALLYPRIME INTEGRATION ---

  bool _isConnectivityError(Object e) {
    final s = e.toString().toLowerCase();
    return s.contains('timeout') ||
        s.contains('timed out') ||
        s.contains('socketexception') ||
        s.contains('clientexception') ||
        s.contains('handshake') ||
        s.contains('connection refused') ||
        s.contains('connection reset') ||
        s.contains('connection abort') ||
        s.contains('connection closed') ||
        s.contains('software caused') ||
        s.contains('broken pipe') ||
        s.contains('network is unreachable') ||
        s.contains('failed host lookup') ||
        s.contains('cannot reach server');
  }

  List<TallySalesVoucher> _filterCachedTallyVouchers({
    String? query,
    DateTime? fromDate,
    DateTime? toDate,
    bool? isProcessed,
    bool? isCancelled,
    int limit = 50,
    int offset = 0,
  }) {
    final source = (_cachedTallyVouchers != null && _cachedTallyVouchers!.isNotEmpty)
        ? _cachedTallyVouchers!
        : OfflineManager().tallyVouchers;

    final q = query?.trim().toLowerCase() ?? '';
    String fmtDate(DateTime d) =>
        '${d.year.toString().padLeft(4, '0')}-${d.month.toString().padLeft(2, '0')}-${d.day.toString().padLeft(2, '0')}';
    final fromStr = fromDate != null ? fmtDate(fromDate) : null;
    final toStr = toDate != null ? fmtDate(toDate) : null;

    final filtered = source.where((v) {
      if (v.isDeleted) return false;
      if (isProcessed != null && v.isProcessed != isProcessed) return false;
      if (isCancelled != null && v.isCancelled != isCancelled) return false;
      if (q.isNotEmpty &&
          !v.voucherNumber.toLowerCase().contains(q) &&
          !v.partyName.toLowerCase().contains(q) &&
          !(v.partyLedgerName ?? '').toLowerCase().contains(q) &&
          !(v.buyerName ?? '').toLowerCase().contains(q)) {
        return false;
      }
      if (!v.matchesRangeOrSyncedInRange(fromStr, toStr)) {
        return false;
      }
      return true;
    }).toList();

    if (offset >= filtered.length) return [];
    final end = (offset + limit) > filtered.length ? filtered.length : (offset + limit);
    return filtered.sublist(offset, end);
  }

  Future<TallyStatus> getTallyStatus({bool forceRefresh = false}) async {
    if (!forceRefresh && _cachedTallyStatus != null && _tallyStatusCacheTime != null) {
      final age = DateTime.now().difference(_tallyStatusCacheTime!);
      if (age < const Duration(seconds: 15)) {
        return _cachedTallyStatus!;
      }
    }
    if (!OfflineManager().isOnline) {
      return _cachedTallyStatus ??
          TallyStatus(
            isConnected: false,
            host: 'localhost',
            port: 9000,
            activeCompany: null,
            isEnabled: true,
            autoSync: true,
            syncIntervalMinutes: 60,
            lastAlterId: 0,
            availableCompanies: const [],
            totalVouchers: OfflineManager().tallyVouchers.length,
            pendingVouchers: OfflineManager().tallyVouchers.length,
            isSyncing: false,
          );
    }
    try {
      final uri = Uri.parse('$_baseUrl/tally/status');
      final res = await _authenticatedGet(uri);
      if (res.statusCode == 200) {
        final data = jsonDecode(res.body) as Map<String, dynamic>;
        final status = TallyStatus.fromJson(data);
        _cachedTallyStatus = status;
        _tallyStatusCacheTime = DateTime.now();
        return status;
      } else {
        String msg = 'Failed to fetch Tally status';
        try {
          msg = jsonDecode(res.body)['detail'] ?? msg;
        } catch (_) {}
        throw Exception(msg);
      }
    } catch (e) {
      if (_isConnectivityError(e) && _cachedTallyStatus != null) {
        return _cachedTallyStatus!;
      }
      if (_isConnectivityError(e)) {
        return TallyStatus(
          isConnected: false,
          host: 'localhost',
          port: 9000,
          activeCompany: null,
          isEnabled: true,
          autoSync: true,
          syncIntervalMinutes: 60,
          lastAlterId: 0,
          availableCompanies: const [],
          totalVouchers: OfflineManager().tallyVouchers.length,
          pendingVouchers: OfflineManager().tallyVouchers.length,
          isSyncing: false,
        );
      }
      rethrow;
    }
  }

  Future<List<TallySalesVoucher>> getTallyVouchers({
    String? query,
    DateTime? fromDate,
    DateTime? toDate,
    bool? isProcessed,
    bool? isCancelled,
    int limit = 50,
    int offset = 0,
    bool forceRefresh = false,
  }) async {
    final bool isDefaultFetch = (query == null || query.trim().isEmpty) && offset == 0 && isProcessed == false;
    final now = DateTime.now();
    if (isDefaultFetch && !forceRefresh && _cachedTallyVouchers != null && _tallyVouchersCacheTime != null) {
      final sameDay = _tallyVouchersCacheTime!.year == now.year &&
          _tallyVouchersCacheTime!.month == now.month &&
          _tallyVouchersCacheTime!.day == now.day;
      final age = now.difference(_tallyVouchersCacheTime!);
      if (sameDay && age < const Duration(seconds: 15)) {
        return _cachedTallyVouchers!;
      }
    }

    if (!OfflineManager().isOnline) {
      return _filterCachedTallyVouchers(
        query: query,
        fromDate: fromDate,
        toDate: toDate,
        isProcessed: isProcessed,
        isCancelled: isCancelled,
        limit: limit,
        offset: offset,
      );
    }

    final queryParams = <String, String>{
      'limit': limit.toString(),
      'offset': offset.toString(),
    };
    if (query != null && query.trim().isNotEmpty) {
      queryParams['q'] = query.trim();
    }
    if (fromDate != null) {
      final y = fromDate.year.toString().padLeft(4, '0');
      final m = fromDate.month.toString().padLeft(2, '0');
      final d = fromDate.day.toString().padLeft(2, '0');
      queryParams['from_date'] = '$y-$m-$d';
    }
    if (toDate != null) {
      final y = toDate.year.toString().padLeft(4, '0');
      final m = toDate.month.toString().padLeft(2, '0');
      final d = toDate.day.toString().padLeft(2, '0');
      queryParams['to_date'] = '$y-$m-$d';
    }
    if (fromDate != null || toDate != null) {
      queryParams['include_synced_in_range'] = 'true';
    }
    if (isProcessed != null) {
      queryParams['is_processed'] = isProcessed.toString();
    }
    if (isCancelled != null) {
      queryParams['is_cancelled'] = isCancelled.toString();
    }

    try {
      final uri = Uri.parse('$_baseUrl/tally/sales-vouchers').replace(queryParameters: queryParams);
      final res = await _authenticatedGet(uri);
      if (res.statusCode == 200) {
        final list = jsonDecode(res.body) as List<dynamic>;
        final rawVouchers = list.map((e) => TallySalesVoucher.fromJson(e as Map<String, dynamic>)).toList();
        final vouchers = rawVouchers.where((v) => !OfflineManager().isLocallyProcessedVoucher(v)).toList();
        if ((query == null || query.trim().isEmpty) && offset == 0 && isProcessed == false) {
          _cachedTallyVouchers = vouchers;
          _tallyVouchersCacheTime = DateTime.now();
          unawaited(OfflineManager().saveTallyVouchers(rawVouchers));
        }
        return vouchers;
      } else {
        if (res.statusCode >= 500) {
          final cachedFallback = _filterCachedTallyVouchers(
            query: query,
            fromDate: fromDate,
            toDate: toDate,
            isProcessed: isProcessed,
            isCancelled: isCancelled,
            limit: limit,
            offset: offset,
          );
          if (cachedFallback.isNotEmpty) {
            return cachedFallback;
          }
        }
        String msg = 'Failed to fetch Tally sales vouchers';
        try {
          msg = jsonDecode(res.body)['detail'] ?? msg;
        } catch (_) {}
        throw Exception(msg);
      }
    } catch (e) {
      if (_isConnectivityError(e)) {
        OfflineManager().markOffline();
        return _filterCachedTallyVouchers(
          query: query,
          fromDate: fromDate,
          toDate: toDate,
          isProcessed: isProcessed,
          isCancelled: isCancelled,
          limit: limit,
          offset: offset,
        );
      }
      final cachedFallback = _filterCachedTallyVouchers(
        query: query,
        fromDate: fromDate,
        toDate: toDate,
        isProcessed: isProcessed,
        isCancelled: isCancelled,
        limit: limit,
        offset: offset,
      );
      if (cachedFallback.isNotEmpty) {
        return cachedFallback;
      }
      rethrow;
    }
  }

  Future<TallySalesVoucher> getTallyVoucherDetail(String voucherId) async {
    final cachedLocal = OfflineManager().getTallyVoucherById(voucherId);
    if (!OfflineManager().isOnline && cachedLocal != null) {
      return cachedLocal;
    }
    try {
      final uri = Uri.parse('$_baseUrl/tally/sales-vouchers/$voucherId');
      final res = await _authenticatedGet(uri);
      if (res.statusCode == 200) {
        final data = jsonDecode(res.body) as Map<String, dynamic>;
        final fresh = TallySalesVoucher.fromJson(data);
        unawaited(OfflineManager().upsertTallyVoucher(fresh));
        return fresh;
      } else {
        if (res.statusCode >= 500 && cachedLocal != null) {
          return cachedLocal;
        }
        String msg = 'Failed to fetch Tally voucher details';
        try {
          msg = jsonDecode(res.body)['detail'] ?? msg;
        } catch (_) {}
        throw Exception(msg);
      }
    } catch (e) {
      if (_isConnectivityError(e) && cachedLocal != null) {
        OfflineManager().markOffline();
        return cachedLocal;
      }
      if (cachedLocal != null) {
        return cachedLocal;
      }
      rethrow;
    }
  }

  Future<Map<String, dynamic>> triggerTallySync({
    bool forceFull = false,
    DateTime? fromDate,
    DateTime? toDate,
  }) async {
    final queryParams = <String, String>{
      'force_full': forceFull.toString(),
    };
    if (fromDate != null) {
      final y = fromDate.year.toString().padLeft(4, '0');
      final m = fromDate.month.toString().padLeft(2, '0');
      final d = fromDate.day.toString().padLeft(2, '0');
      queryParams['from_date'] = '$y-$m-$d';
    }
    if (toDate != null) {
      final y = toDate.year.toString().padLeft(4, '0');
      final m = toDate.month.toString().padLeft(2, '0');
      final d = toDate.day.toString().padLeft(2, '0');
      queryParams['to_date'] = '$y-$m-$d';
    }
    final uri = Uri.parse('$_baseUrl/tally/sync').replace(queryParameters: queryParams);
    final res = await _authenticatedPost(uri);
    if (res.statusCode == 200) {
      invalidateTallyVouchersCache();
      return jsonDecode(res.body) as Map<String, dynamic>;
    } else {
      String msg = 'Failed to trigger Tally sync';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<bool> markTallyVoucherProcessed(
    String voucherId, {
    bool processed = true,
    String? notes,
  }) async {
    final queryParams = <String, String>{
      'processed': processed.toString(),
    };
    if (notes != null && notes.isNotEmpty) {
      queryParams['notes'] = notes;
    }
    final uri = Uri.parse('$_baseUrl/tally/sales-vouchers/$voucherId/mark-processed')
        .replace(queryParameters: queryParams);
    final res = await _authenticatedPost(uri);
    if (res.statusCode == 200) {
      if (processed) {
        _cachedTallyVouchers?.removeWhere((v) => v.id == voucherId);
        unawaited(OfflineManager().removeTallyVoucherLocally(voucherId: voucherId));
        unawaited(OfflineManager().clearProcessedTallyLock(voucherId: voucherId));
      }
      return true;
    } else {
      String msg = 'Failed to update voucher status';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<bool> deleteTallyVoucher(String voucherId, {String? billNumber}) async {
    final uri = Uri.parse('$_baseUrl/tally/sales-vouchers/$voucherId');
    var res = await _client.delete(uri, headers: _headers()).timeout(const Duration(seconds: 10));
    if (res.statusCode == 401 && _refreshToken != null) {
      final refreshed = await _refreshTokenNow();
      if (refreshed) {
        res = await _client.delete(uri, headers: _headers()).timeout(const Duration(seconds: 10));
      }
    }
    if (res.statusCode == 200 || res.statusCode == 204) {
      final bLow = billNumber?.trim().toLowerCase();
      _cachedTallyVouchers?.removeWhere((v) =>
          v.id == voucherId ||
          (bLow != null && bLow.isNotEmpty && v.voucherNumber.trim().toLowerCase() == bLow));
      unawaited(OfflineManager().removeTallyVoucherLocally(
        voucherId: voucherId,
        billNumber: billNumber,
      ));
      return true;
    } else {
      String msg = 'Failed to delete voucher';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }

  Future<Product?> assignProductBrand({
    required String brand,
    bool? hasDualSerial,
    String? productId,
    String? voucherItemId,
    String? itemName,
    String? categoryId,
  }) async {
    final body = jsonEncode({
      'brand': brand,
      'has_dual_serial': ?hasDualSerial,
      'product_id': ?productId,
      'voucher_item_id': ?voucherItemId,
      'item_name': ?itemName,
      'category_id': ?categoryId,
    });

    final uri = Uri.parse('$_baseUrl/tally/assign-brand');
    final res = await _authenticatedPost(uri, body: body);
    if (res.statusCode == 200) {
      final data = jsonDecode(res.body) as Map<String, dynamic>;
      final updatedProduct = Product.fromJson(data);
      try {
        OfflineManager().updateProduct(updatedProduct);
      } catch (_) {}
      return updatedProduct;
    } else {
      String msg = 'Failed to assign brand';
      try {
        msg = jsonDecode(res.body)['detail'] ?? msg;
      } catch (_) {}
      throw Exception(msg);
    }
  }
}
