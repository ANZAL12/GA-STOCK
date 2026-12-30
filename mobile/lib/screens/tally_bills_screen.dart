import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../models/models.dart';
import '../services/api_service.dart';
import '../services/background_sync_service.dart';
import '../services/offline_manager.dart';
import '../services/sound_service.dart';
import '../services/websocket_service.dart';
import '../widgets/brand_selection_dialog.dart';
import '../widgets/search_matcher.dart';
import '../widgets/top_toast.dart';
import 'outward_screen.dart';

bool _isVoucherItemScanRequired(ApiService api, TallyVoucherItem itm) {
  if (!itm.serialNumberRequired) return false;
  final prodPool = api.cachedProducts ?? OfflineManager().products;
  final pid = (itm.productId ?? '').trim().toLowerCase();
  if (pid.isNotEmpty) {
    final p = prodPool.where((prod) => prod.id.toLowerCase() == pid).firstOrNull;
    if (p != null) return p.serialNumberRequired;
  }
  return true;
}

class TallyBillsScreen extends StatefulWidget {
  const TallyBillsScreen({super.key});

  @override
  State<TallyBillsScreen> createState() => _TallyBillsScreenState();
}

class _TallyBillsScreenState extends State<TallyBillsScreen> {
  final ApiService _api = ApiService();

  final TextEditingController _searchController = TextEditingController();
  Timer? _debounceTimer;

  bool _loading = true;
  bool _syncing = false;
  bool _billAlertsEnabled = true;
  bool _osNotifEnabled = true;
  String? _errorMessage;
  String? _offlineNotice;

  DateTime get _effectiveToDate {
    final now = DateTime.now();
    return DateTime(now.year, now.month, now.day);
  }

  DateTime get _effectiveFromDate {
    return _effectiveToDate.subtract(const Duration(days: 10));
  }

  bool _isRecentVoucher(TallySalesVoucher v) {
    return v.isWithinLastDays(10, _effectiveToDate);
  }

  TallyStatus? _tallyStatus;
  List<TallySalesVoucher> _allVouchers = [];
  List<TallySalesVoucher> _vouchers = [];
  StreamSubscription? _wsSubscription;
  StreamSubscription? _bgSyncSubscription;
  VoidCallback? _newBillSub;
  String? _openingVoucherId;
  int _loadSeq = 0;

  bool _matchesSearch(TallySalesVoucher v, [String? rawQuery]) {
    final q = (rawQuery ?? _searchController.text).trim();
    if (q.isEmpty) return true;
    return matchesFlexibleSearch(q, [
      v.voucherNumber,
      v.partyName,
      v.partyLedgerName,
      v.buyerName,
    ]);
  }

  List<TallySalesVoucher> _filterVouchers(Iterable<TallySalesVoucher> source, [String? rawQuery]) {
    return source
        .where((v) => !v.isProcessed && !v.isCancelled && !v.isDeleted && _isRecentVoucher(v) && _matchesSearch(v, rawQuery))
        .toList();
  }

  @override
  void initState() {
    super.initState();
    _api.tallyBillProcessedNotifier.addListener(_onBillProcessed);
    _initLiveUpdates();
    _loadAlertStatus();
    // 0ms instant display from RAM or persistent disk cache
    final initialSource = (_api.cachedTallyVouchers != null && _api.cachedTallyVouchers!.isNotEmpty)
        ? _api.cachedTallyVouchers!
        : OfflineManager().tallyVouchers;
    if (initialSource.isNotEmpty) {
      final cachedAll = initialSource
          .where((v) => !v.isProcessed && !v.isCancelled && !v.isDeleted && _isRecentVoucher(v))
          .toList();
      if (cachedAll.isNotEmpty) {
        _allVouchers = cachedAll;
        _vouchers = _filterVouchers(cachedAll);
        _loading = false;
      }
    }
    if (_api.cachedTallyStatus != null) {
      _tallyStatus = _api.cachedTallyStatus;
    }
    _loadData(showIndicator: _vouchers.isEmpty);
  }

  void _initLiveUpdates() {
    WebSocketService().connect();
    _wsSubscription = WebSocketService().stream.listen((event) {
      if (!mounted) return;
      final type = event['event']?.toString() ?? event['type']?.toString();
      final data = event['data'];

      if (type == 'tally_bill_created' && data is Map<String, dynamic>) {
        try {
          final vch = TallySalesVoucher.fromJson(data);

          // Strictly ignore dispatched, cancelled, deleted, or older-than-10-days bills
          if (vch.isProcessed || vch.isCancelled || vch.isDeleted || (vch.createdAt != null && !_isRecentVoucher(vch))) {
            setState(() {
              _allVouchers.removeWhere((v) =>
                  v.id == vch.id ||
                  v.voucherNumber.trim().toLowerCase() == vch.voucherNumber.trim().toLowerCase());
              _vouchers.removeWhere((v) =>
                  v.id == vch.id ||
                  v.voucherNumber.trim().toLowerCase() == vch.voucherNumber.trim().toLowerCase());
            });
            return;
          }

          setState(() {
            _allVouchers.removeWhere((v) =>
                v.id == vch.id ||
                v.voucherNumber.trim().toLowerCase() == vch.voucherNumber.trim().toLowerCase());
            _allVouchers.insert(0, vch);
            _vouchers = _filterVouchers(_allVouchers);
          });

          if (_matchesSearch(vch)) {
            HapticFeedback.mediumImpact();
            SoundService().playScannerBeep();
            final ledgerName = (vch.partyLedgerName != null && vch.partyLedgerName!.trim().isNotEmpty)
                ? vch.partyLedgerName!.trim()
                : vch.partyName;
            TopToast.show(
              context,
              message: 'New Bill: $ledgerName (${vch.voucherNumber})',
              backgroundColor: const Color(0xFF0284C7),
            );
          }
        } catch (e) {
          debugPrint('[TallyBills] Failed to parse real-time voucher: $e');
        }
      } else if ((type == 'tally_bill_cancelled' || type == 'bill_cancelled') && data is Map<String, dynamic>) {
        final bNum = (data['bill_number'] ?? data['voucher_number'])?.toString().trim().toLowerCase();
        final bId = data['id']?.toString();
        setState(() {
          _allVouchers.removeWhere((v) =>
              (bId != null && v.id == bId) ||
              (bNum != null && bNum.isNotEmpty && v.voucherNumber.trim().toLowerCase() == bNum));
          _vouchers.removeWhere((v) =>
              (bId != null && v.id == bId) ||
              (bNum != null && bNum.isNotEmpty && v.voucherNumber.trim().toLowerCase() == bNum));
        });
      } else if (type == 'tally_bill_processed' && data is Map<String, dynamic>) {
        final processedId = data['id']?.toString();
        final voucherNum = data['voucher_number']?.toString().trim().toLowerCase();
        setState(() {
          _allVouchers.removeWhere((x) =>
              x.id == processedId ||
              x.voucherNumber.trim().toLowerCase() == voucherNum);
          _vouchers.removeWhere((x) =>
              x.id == processedId ||
              x.voucherNumber.trim().toLowerCase() == voucherNum);
        });
      }
    });

    _newBillSub = () {
      final newBill = _api.latestTallyBillNotifier.value;
      if (newBill != null && mounted && _isRecentVoucher(newBill)) {
        setState(() {
          _allVouchers.removeWhere((v) =>
              v.id == newBill.id ||
              v.voucherNumber.trim().toLowerCase() == newBill.voucherNumber.trim().toLowerCase());
          _allVouchers.insert(0, newBill);
          _vouchers = _filterVouchers(_allVouchers);
        });
      }
    };
    _api.latestTallyBillNotifier.addListener(_newBillSub!);

    _bgSyncSubscription = BackgroundSyncService().stream.listen((_) {
      if (!mounted) return;
      final fresh = OfflineManager().tallyVouchers
          .where((v) => !v.isProcessed && !v.isCancelled && !v.isDeleted && _isRecentVoucher(v))
          .toList();
      setState(() {
        _allVouchers = fresh;
        _vouchers = _filterVouchers(fresh);
        _loading = false;
      });
    });
  }

  void _onBillProcessed() {
    if (mounted) {
      final processedId = _api.tallyBillProcessedNotifier.value;
      if (processedId != null) {
        setState(() {
          _vouchers.removeWhere((x) =>
              x.id == processedId ||
              x.voucherNumber.trim().toLowerCase() == processedId.trim().toLowerCase());
        });
      }
      _loadData(showIndicator: false);
    }
  }

  @override
  void dispose() {
    _api.tallyBillProcessedNotifier.removeListener(_onBillProcessed);
    if (_newBillSub != null) {
      _api.latestTallyBillNotifier.removeListener(_newBillSub!);
    }
    _wsSubscription?.cancel();
    _bgSyncSubscription?.cancel();
    _searchController.dispose();
    _debounceTimer?.cancel();
    super.dispose();
  }

  Future<void> _loadData({bool showIndicator = true}) async {
    final seq = ++_loadSeq;
    final currentQuery = _searchController.text.trim();
    // 1. Instant 0ms render from RAM or persistent disk cache if available
    final localSource = (_api.cachedTallyVouchers != null && _api.cachedTallyVouchers!.isNotEmpty)
        ? _api.cachedTallyVouchers!
        : OfflineManager().tallyVouchers;
    if (_allVouchers.isEmpty && localSource.isNotEmpty) {
      final cachedAll = localSource
          .where((v) => !v.isProcessed && !v.isCancelled && !v.isDeleted && _isRecentVoucher(v))
          .toList();
      if (cachedAll.isNotEmpty) {
        setState(() {
          _allVouchers = cachedAll;
          _vouchers = _filterVouchers(cachedAll, currentQuery);
          _loading = false;
        });
      }
    } else if (showIndicator && _vouchers.isEmpty) {
      setState(() {
        _loading = true;
        _errorMessage = null;
      });
    }

    try {
      // 2. Fetch last 10 days pending vouchers first and render IMMEDIATELY
      final fromDate = _effectiveFromDate;
      final toDate = _effectiveToDate;
      final vouchersFuture = _api.getTallyVouchers(
        query: currentQuery.isEmpty ? null : currentQuery,
        fromDate: fromDate,
        toDate: toDate,
        isProcessed: false,
        isCancelled: false,
        limit: 150,
      );

      // Status check runs asynchronously in background, NEVER blocking the bills list
      _api.getTallyStatus().then((status) {
        if (mounted) {
          setState(() => _tallyStatus = status);
        }
      }).catchError((_) {});

      final rawVouchers = await vouchersFuture;
      if (!mounted || seq != _loadSeq) return;

      final strictlyFiltered = rawVouchers.where((v) {
        if (v.isProcessed || v.isCancelled || v.isDeleted || !_isRecentVoucher(v)) return false;
        return true;
      }).toList();

      setState(() {
        if (currentQuery.isEmpty) {
          _allVouchers = strictlyFiltered;
        }
        _vouchers = _filterVouchers(strictlyFiltered);
        _loading = false;
        _errorMessage = null;
        _offlineNotice = OfflineManager().isOnline
            ? null
            : 'Offline mode — showing already synced bills';
      });
    } catch (e) {
      if (!mounted || seq != _loadSeq) return;
      final fallbackSource = _allVouchers.isNotEmpty ? _allVouchers : localSource;
      if (fallbackSource.isNotEmpty) {
        setState(() {
          if (_allVouchers.isEmpty) {
            _allVouchers = fallbackSource
                .where((v) => !v.isProcessed && !v.isCancelled && !v.isDeleted && _isRecentVoucher(v))
                .toList();
          }
          _vouchers = _filterVouchers(_allVouchers, currentQuery);
          _loading = false;
          _errorMessage = null;
          _offlineNotice = 'Server unreachable — showing already synced bills';
        });
      } else {
        setState(() {
          _loading = false;
          _errorMessage = e.toString().replaceAll('Exception:', '').trim();
        });
      }
    }
  }

  Future<void> _triggerSync({bool forceFull = false}) async {
    if (_syncing) return;
    setState(() => _syncing = true);
    HapticFeedback.lightImpact();

    try {
      final fromDate = _effectiveFromDate;
      final toDate = _effectiveToDate;
      final res = await _api.triggerTallySync(
        forceFull: forceFull,
        fromDate: forceFull ? fromDate : null,
        toDate: forceFull ? toDate : null,
      );
      if (!mounted) return;
      final msg = res['message'] ?? 'Tally synchronization completed!';
      TopToast.show(context, message: msg, backgroundColor: const Color(0xFF059669));
      await _loadData(showIndicator: false);
    } catch (e) {
      if (!mounted) return;
      final err = e.toString().replaceAll('Exception:', '').trim();
      TopToast.show(context, message: 'Sync failed: $err', backgroundColor: const Color(0xFFDC2626));
    } finally {
      if (mounted) setState(() => _syncing = false);
    }
  }

  Future<void> _loadAlertStatus() async {
    final bg = BackgroundSyncService();
    final enabled = await bg.getBillAlertsEnabled();
    final osAllowed = await bg.areNotificationsEnabled();
    if (!mounted) return;
    setState(() {
      _billAlertsEnabled = enabled;
      _osNotifEnabled = osAllowed;
    });
  }

  Future<void> _showAlertSettingsDialog() async {
    final bg = BackgroundSyncService();
    bool alertsOn = await bg.getBillAlertsEnabled();
    bool osAllowed = await bg.areNotificationsEnabled();
    bool batteryOk = await bg.isIgnoringBatteryOptimizations();
    if (!mounted) return;

    await showDialog(
      context: context,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setDlgState) => AlertDialog(
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
          title: const Row(
            children: [
              Icon(Icons.notifications_active_rounded, color: Color(0xFF3C3489)),
              SizedBox(width: 8),
              Text('Bill Notification Alerts', style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
            ],
          ),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              SwitchListTile.adaptive(
                contentPadding: EdgeInsets.zero,
                title: const Text('Allow Bill Alerts', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w600)),
                subtitle: const Text(
                  'Play sound & show pop-up notification when a new Tally bill arrives in background',
                  style: TextStyle(fontSize: 12),
                ),
                value: alertsOn,
                onChanged: (val) async {
                  await bg.setBillAlertsEnabled(val);
                  final nowOs = await bg.areNotificationsEnabled();
                  setDlgState(() {
                    alertsOn = val;
                    osAllowed = nowOs;
                  });
                  if (mounted) {
                    setState(() {
                      _billAlertsEnabled = val;
                      _osNotifEnabled = nowOs;
                    });
                  }
                },
              ),
              const Divider(height: 16),
              Row(
                children: [
                  Icon(
                    osAllowed ? Icons.check_circle_rounded : Icons.warning_amber_rounded,
                    size: 18,
                    color: osAllowed ? const Color(0xFF059669) : const Color(0xFFD97706),
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      osAllowed ? 'Android notifications allowed' : 'Android notifications blocked in System Settings',
                      style: const TextStyle(fontSize: 12.5),
                    ),
                  ),
                ],
              ),
              if (!osAllowed) ...[
                const SizedBox(height: 8),
                SizedBox(
                  width: double.infinity,
                  child: OutlinedButton.icon(
                    icon: const Icon(Icons.settings_outlined, size: 16),
                    label: const Text('Allow in Android Settings'),
                    onPressed: () async {
                      await bg.openNotificationSettings();
                    },
                  ),
                ),
              ],
              const SizedBox(height: 10),
              Row(
                children: [
                  Icon(
                    batteryOk ? Icons.battery_charging_full_rounded : Icons.battery_alert_rounded,
                    size: 18,
                    color: batteryOk ? const Color(0xFF059669) : const Color(0xFFD97706),
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      batteryOk ? 'Unrestricted background battery enabled' : 'Battery optimization may delay background alerts',
                      style: const TextStyle(fontSize: 12.5),
                    ),
                  ),
                ],
              ),
              if (!batteryOk) ...[
                const SizedBox(height: 8),
                SizedBox(
                  width: double.infinity,
                  child: OutlinedButton.icon(
                    icon: const Icon(Icons.bolt_rounded, size: 16),
                    label: const Text('Allow Unrestricted Battery'),
                    onPressed: () async {
                      await bg.requestIgnoreBatteryOptimizations();
                    },
                  ),
                ),
              ],
            ],
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(ctx),
              child: const Text('Done'),
            ),
          ],
        ),
      ),
    );
    await _loadAlertStatus();
  }

  void _onSearchChanged(String val) {
    // 0ms instant local filter by invoice number / party name + immediate clear button state
    if (_allVouchers.isNotEmpty) {
      setState(() {
        _vouchers = _filterVouchers(_allVouchers, val);
      });
    } else {
      setState(() {});
    }
    _debounceTimer?.cancel();
    _debounceTimer = Timer(const Duration(milliseconds: 300), () {
      _loadData(showIndicator: false);
    });
  }

  bool _isItemScanRequired(TallyVoucherItem itm) => _isVoucherItemScanRequired(_api, itm);

  Future<void> _markNoSerialBillDone(TallySalesVoucher v) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
        title: const Text('Complete Without Serial Scan?', style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
        content: Text(
          'All items in Bill ${v.voucherNumber} (${v.partyName}) have "Show in Bills (Scan Serial)" turned off.\n\nMark this bill as completed?',
          style: const TextStyle(fontSize: 13),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
          ElevatedButton(
            style: ElevatedButton.styleFrom(backgroundColor: const Color(0xFF059669), foregroundColor: Colors.white),
            onPressed: () => Navigator.pop(ctx, true),
            child: const Text('Mark Done'),
          ),
        ],
      ),
    );
    if (confirmed != true || !mounted) return;
    setState(() => _openingVoucherId = v.id);
    try {
      await _api.markTallyVoucherProcessed(
        v.id,
        processed: true,
        notes: 'Completed without serial scan (no serial-required items)',
      );
      if (!mounted) return;
      setState(() {
        _allVouchers.removeWhere((x) => x.id == v.id);
        _vouchers.removeWhere((x) => x.id == v.id);
      });
      TopToast.show(context, message: 'Bill ${v.voucherNumber} marked complete!', backgroundColor: const Color(0xFF059669));
    } catch (e) {
      if (mounted) {
        TopToast.show(context, message: e.toString().replaceAll('Exception:', '').trim(), backgroundColor: const Color(0xFFDC2626));
      }
    } finally {
      if (mounted) setState(() => _openingVoucherId = null);
    }
  }

  Future<void> _openOutwardScan(TallySalesVoucher v) async {
    if (_openingVoucherId != null) return;
    setState(() => _openingVoucherId = v.id);
    HapticFeedback.lightImpact();

    try {
      // Ensure full voucher items are loaded
      TallySalesVoucher fullV = v;
      if (fullV.items.isEmpty) {
        try {
          fullV = await _api.getTallyVoucherDetail(v.id);
        } catch (_) {}
      }

      // Check if any items need brand selection
      if (mounted) {
        final confirmed = await TallyBrandHelper.checkAndPromptBrands(
          context: context,
          voucher: fullV,
          api: _api,
          products: _api.cachedProducts ?? OfflineManager().products,
        );
        if (!confirmed) return;
      }

      if (!mounted) return;
      final didDispatch = await Navigator.push<bool>(
        context,
        MaterialPageRoute(
          builder: (_) => OutwardScreen(fromTallyVoucher: fullV),
        ),
      );
      if (didDispatch == true && mounted) {
        setState(() {
          _vouchers.removeWhere((x) => x.id == v.id);
        });
      }
      _loadData(showIndicator: false);
    } finally {
      if (mounted) {
        setState(() => _openingVoucherId = null);
      }
    }
  }

  Future<void> _openVoucherDetail(TallySalesVoucher summary) async {
    HapticFeedback.lightImpact();
    await showDialog(
      context: context,
      barrierDismissible: true,
      builder: (ctx) => _VoucherDetailDialog(
        voucherId: summary.id,
        initialSummary: summary,
        onStatusChanged: () => _loadData(showIndicator: false),
      ),
    );
    _loadData(showIndicator: false);
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFFF8FAFC),
      appBar: AppBar(
        elevation: 0,
        backgroundColor: const Color(0xFF1E1B4B),
        foregroundColor: Colors.white,
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text(
              'TallyPrime Sales Bills',
              style: TextStyle(fontSize: 18, fontWeight: FontWeight.bold),
            ),
            if (_tallyStatus != null)
              Text(
                _tallyStatus!.isConnected ? 'Tally Connected' : 'Tally Offline',
                style: const TextStyle(fontSize: 11, color: Color(0xFFC7D2FE)),
              ),
          ],
        ),
        actions: [
          IconButton(
            tooltip: 'Bill Alert Settings',
            icon: Icon(
              (_billAlertsEnabled && _osNotifEnabled)
                  ? Icons.notifications_active_rounded
                  : Icons.notifications_off_outlined,
              color: (_billAlertsEnabled && _osNotifEnabled)
                  ? Colors.white
                  : const Color(0xFFFCD34D),
            ),
            onPressed: _showAlertSettingsDialog,
          ),
          IconButton(
            tooltip: 'Sync from Tally',
            icon: _syncing
                ? const SizedBox(
                    width: 20,
                    height: 20,
                    child: CircularProgressIndicator(
                      strokeWidth: 2.5,
                      valueColor: AlwaysStoppedAnimation<Color>(Colors.white),
                    ),
                  )
                : const Icon(Icons.sync_rounded),
            onPressed: _syncing ? null : () => _triggerSync(),
          ),
          const SizedBox(width: 8),
        ],
      ),
      body: RefreshIndicator(
        onRefresh: () => _triggerSync(),
        color: const Color(0xFF3C3489),
        child: Column(
          children: [
            // Search Bar
            _buildSearchBar(),

            // Filter Chips (Last 10 Days Pending)
            _buildFilterChips(),

            if (_offlineNotice != null)
              Container(
                width: double.infinity,
                margin: const EdgeInsets.fromLTRB(16, 4, 16, 4),
                padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
                decoration: BoxDecoration(
                  color: const Color(0xFFFFFBEB),
                  borderRadius: BorderRadius.circular(10),
                  border: Border.all(color: const Color(0xFFFDE68A)),
                ),
                child: Row(
                  children: [
                    const Icon(Icons.cloud_off_rounded, size: 16, color: Color(0xFFD97706)),
                    const SizedBox(width: 8),
                    Expanded(
                      child: Text(
                        _offlineNotice!,
                        style: const TextStyle(
                          fontSize: 12,
                          fontWeight: FontWeight.w600,
                          color: Color(0xFF92400E),
                        ),
                      ),
                    ),
                  ],
                ),
              ),

            // List of Sales Bills
            Expanded(
              child: _buildBody(),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildSearchBar() {
    return Container(
      padding: const EdgeInsets.fromLTRB(16, 12, 16, 8),
      child: Container(
        decoration: BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: const Color(0xFFCBD5E1)),
        ),
        child: TextField(
          controller: _searchController,
          onChanged: _onSearchChanged,
          textInputAction: TextInputAction.search,
          onSubmitted: (_) {
            _debounceTimer?.cancel();
            _loadData(showIndicator: false);
          },
          decoration: InputDecoration(
            hintText: 'Search by invoice number (e.g. GA/...) or party...',
            hintStyle: const TextStyle(fontSize: 13, color: Color(0xFF94A3B8)),
            prefixIcon: const Icon(Icons.search, size: 20, color: Color(0xFF64748B)),
            suffixIcon: _searchController.text.isNotEmpty
                ? IconButton(
                    icon: const Icon(Icons.clear, size: 18),
                    onPressed: () {
                      _debounceTimer?.cancel();
                      _searchController.clear();
                      setState(() {
                        _vouchers = _filterVouchers(_allVouchers, '');
                      });
                      _loadData(showIndicator: false);
                    },
                  )
                : null,
            border: InputBorder.none,
            contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
          ),
        ),
      ),
    );
  }

  Widget _buildFilterChips() {
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 4),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.end,
        children: [
          Text(
            '${_vouchers.length} pending',
            style: const TextStyle(
              fontSize: 12,
              color: Color(0xFF64748B),
              fontWeight: FontWeight.w600,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildBody() {
    if (_loading) {
      return const Center(
        child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            CircularProgressIndicator(strokeWidth: 3, color: Color(0xFF3C3489)),
            SizedBox(height: 14),
            Text('Loading Tally sales bills...', style: TextStyle(color: Color(0xFF64748B), fontSize: 13)),
          ],
        ),
      );
    }

    if (_errorMessage != null) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              const Icon(Icons.error_outline_rounded, size: 48, color: Color(0xFFDC2626)),
              const SizedBox(height: 12),
              Text(
                'Could not load Tally bills\n$_errorMessage',
                textAlign: TextAlign.center,
                style: const TextStyle(color: Color(0xFF475569), fontSize: 13),
              ),
              const SizedBox(height: 16),
              ElevatedButton.icon(
                style: ElevatedButton.styleFrom(
                  backgroundColor: const Color(0xFF3C3489),
                  foregroundColor: Colors.white,
                ),
                icon: const Icon(Icons.refresh_rounded, size: 18),
                label: const Text('Try Again'),
                onPressed: () => _loadData(),
              ),
            ],
          ),
        ),
      );
    }

    if (_vouchers.isEmpty) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              const Icon(Icons.receipt_long_outlined, size: 54, color: Color(0xFF94A3B8)),
              const SizedBox(height: 14),
              const Text(
                'No Pending Bills',
                style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold, color: Color(0xFF1E293B)),
              ),
              const SizedBox(height: 6),
              const Text(
                'All sales bills have been dispatched or no new bills were generated in Tally.',
                textAlign: TextAlign.center,
                style: TextStyle(fontSize: 12, color: Color(0xFF64748B)),
              ),
              const SizedBox(height: 16),
              OutlinedButton.icon(
                icon: const Icon(Icons.sync_rounded, size: 18),
                label: const Text('Sync From Tally'),
                onPressed: _syncing ? null : () => _triggerSync(),
              ),
            ],
          ),
        ),
      );
    }

    return ListView.builder(
      padding: const EdgeInsets.fromLTRB(16, 6, 16, 24),
      itemCount: _vouchers.length,
      itemBuilder: (ctx, idx) {
        final v = _vouchers[idx];
        return _buildDismissibleVoucherCard(v);
      },
    );
  }

  Widget _buildDismissibleVoucherCard(TallySalesVoucher v) {
    return Dismissible(
      key: ValueKey('voucher_${v.id}'),
      direction: DismissDirection.endToStart,
      background: const SizedBox.shrink(),
      secondaryBackground: Container(
        margin: const EdgeInsets.only(bottom: 10),
        padding: const EdgeInsets.symmetric(horizontal: 20),
        decoration: BoxDecoration(
          color: const Color(0xFFDC2626),
          borderRadius: BorderRadius.circular(14),
        ),
        alignment: Alignment.centerRight,
        child: const Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(Icons.delete_outline_rounded, color: Colors.white, size: 24),
            SizedBox(width: 8),
            Text(
              'Delete',
              style: TextStyle(
                color: Colors.white,
                fontWeight: FontWeight.bold,
                fontSize: 14,
                letterSpacing: 0.2,
              ),
            ),
          ],
        ),
      ),
      confirmDismiss: (direction) async {
        if (direction == DismissDirection.endToStart) {
          HapticFeedback.mediumImpact();
          return await _confirmAndDeleteBill(v);
        }
        return false;
      },
      child: _buildVoucherCard(v),
    );
  }

  Future<bool> _confirmAndDeleteBill(TallySalesVoucher v) async {
    final confirmed = await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (dialogCtx) {
        bool deleting = false;
        String? deleteError;

        return StatefulBuilder(
          builder: (context, setDialogState) {
            return AlertDialog(
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
              titlePadding: const EdgeInsets.fromLTRB(20, 20, 20, 10),
              contentPadding: const EdgeInsets.symmetric(horizontal: 20),
              actionsPadding: const EdgeInsets.fromLTRB(16, 12, 16, 16),
              title: Row(
                children: [
                  Container(
                    padding: const EdgeInsets.all(10),
                    decoration: BoxDecoration(
                      color: const Color(0xFFFEE2E2),
                      borderRadius: BorderRadius.circular(12),
                    ),
                    child: const Icon(
                      Icons.delete_outline_rounded,
                      color: Color(0xFFDC2626),
                      size: 24,
                    ),
                  ),
                  const SizedBox(width: 12),
                  const Expanded(
                    child: Text(
                      'Delete Bill?',
                      style: TextStyle(
                        fontSize: 18,
                        fontWeight: FontWeight.bold,
                        color: Color(0xFF0F172A),
                      ),
                    ),
                  ),
                ],
              ),
              content: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const SizedBox(height: 6),
                  RichText(
                    text: TextSpan(
                      style: const TextStyle(fontSize: 14, color: Color(0xFF334155), height: 1.4),
                      children: [
                        const TextSpan(text: 'Are you sure you want to delete bill '),
                        TextSpan(
                          text: v.voucherNumber,
                          style: const TextStyle(fontWeight: FontWeight.bold, color: Color(0xFF0F172A)),
                        ),
                        if (v.partyName.isNotEmpty) ...[
                          const TextSpan(text: ' for '),
                          TextSpan(
                            text: v.partyName,
                            style: const TextStyle(fontWeight: FontWeight.w600, color: Color(0xFF0F172A)),
                          ),
                        ],
                        const TextSpan(text: '?'),
                      ],
                    ),
                  ),
                  const SizedBox(height: 14),
                  Container(
                    padding: const EdgeInsets.all(12),
                    decoration: BoxDecoration(
                      color: const Color(0xFFFEF3C7),
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(color: const Color(0xFFFDE68A)),
                    ),
                    child: const Row(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Icon(Icons.info_outline_rounded, color: Color(0xFFB45309), size: 18),
                        SizedBox(width: 8),
                        Expanded(
                          child: Text(
                            'Note: This deletes the bill from GA STOCK so it will not appear for scanning.',
                            style: TextStyle(
                              fontSize: 12,
                              color: Color(0xFF92400E),
                              height: 1.35,
                              fontWeight: FontWeight.w500,
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                  if (deleteError != null) ...[
                    const SizedBox(height: 12),
                    Text(
                      deleteError!,
                      style: const TextStyle(fontSize: 12, color: Color(0xFFDC2626), fontWeight: FontWeight.w500),
                    ),
                  ],
                ],
              ),
              actions: [
                TextButton(
                  onPressed: deleting ? null : () => Navigator.pop(dialogCtx, false),
                  child: const Text(
                    'Cancel',
                    style: TextStyle(color: Color(0xFF64748B), fontWeight: FontWeight.w600),
                  ),
                ),
                FilledButton.icon(
                  style: FilledButton.styleFrom(
                    backgroundColor: const Color(0xFFDC2626),
                    foregroundColor: Colors.white,
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                  ),
                  onPressed: deleting
                      ? null
                      : () async {
                          setDialogState(() {
                            deleting = true;
                            deleteError = null;
                          });
                          try {
                            await _api.deleteTallyVoucher(v.id, billNumber: v.voucherNumber);
                            if (dialogCtx.mounted) {
                              Navigator.pop(dialogCtx, true);
                            }
                          } catch (e) {
                            setDialogState(() {
                              deleting = false;
                              deleteError = e.toString().replaceAll('Exception:', '').trim();
                            });
                          }
                        },
                  icon: deleting
                      ? const SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2, color: Colors.white),
                        )
                      : const Icon(Icons.delete_rounded, size: 16),
                  label: Text(deleting ? 'Deleting...' : 'Delete Bill'),
                ),
              ],
            );
          },
        );
      },
    );

    if (confirmed == true) {
      if (mounted) {
        setState(() {
          _vouchers.removeWhere((item) => item.id == v.id);
        });
        HapticFeedback.lightImpact();
        TopToast.show(
          context,
          message: 'Bill ${v.voucherNumber} removed from GA STOCK',
          backgroundColor: const Color(0xFFDC2626),
        );
      }
      return true;
    }

    return false;
  }

  Widget _buildVoucherCard(TallySalesVoucher v) {
    final bool isOpening = _openingVoucherId == v.id;
    final bool anyOpening = _openingVoucherId != null;

    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      decoration: BoxDecoration(
        color: isOpening ? const Color(0xFFF5F3FF) : Colors.white,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(
          color: isOpening ? const Color(0xFF6366F1) : const Color(0xFFE2E8F0),
          width: isOpening ? 1.8 : 1.0,
        ),
        boxShadow: [
          BoxShadow(
            color: isOpening ? const Color(0x1F6366F1) : const Color(0x06000000),
            blurRadius: isOpening ? 8 : 4,
            offset: const Offset(0, 2),
          ),
        ],
      ),
      child: Material(
        color: Colors.transparent,
        borderRadius: BorderRadius.circular(14),
        child: InkWell(
          onTap: anyOpening ? null : () => _openOutwardScan(v),
          borderRadius: BorderRadius.circular(14),
          child: Padding(
            padding: const EdgeInsets.all(14),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                // Top Row: Invoice # + Date + Details Icon
                Row(
                  children: [
                    Container(
                      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                      decoration: BoxDecoration(
                        color: const Color(0xFFF1F5F9),
                        borderRadius: BorderRadius.circular(6),
                      ),
                      child: Text(
                        v.voucherNumber,
                        style: const TextStyle(
                          fontFamily: 'monospace',
                          fontSize: 13,
                          fontWeight: FontWeight.bold,
                          color: Color(0xFF0F172A),
                        ),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Text(
                      v.voucherDate,
                      style: const TextStyle(fontSize: 12, color: Color(0xFF64748B)),
                    ),
                    const Spacer(),
                    IconButton(
                      icon: const Icon(Icons.info_outline, size: 18, color: Color(0xFF94A3B8)),
                      tooltip: 'View Bill Info',
                      padding: EdgeInsets.zero,
                      constraints: const BoxConstraints(),
                      onPressed: () => _openVoucherDetail(v),
                    ),
                  ],
                ),
                const SizedBox(height: 8),

                // Party Name
                Text(
                  v.partyName,
                  style: const TextStyle(
                    fontSize: 14.5,
                    fontWeight: FontWeight.bold,
                    color: Color(0xFF1E293B),
                  ),
                ),
                if (v.vehicleNumber != null && v.vehicleNumber!.isNotEmpty) ...[
                  const SizedBox(height: 3),
                  Row(
                    children: [
                      const Icon(Icons.local_shipping_outlined, size: 14, color: Color(0xFF0284C7)),
                      const SizedBox(width: 4),
                      Flexible(
                        child: Text(
                          'Vehicle: ${v.vehicleNumber!}',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(
                            fontSize: 12,
                            fontWeight: FontWeight.w600,
                            color: Color(0xFF0369A1),
                          ),
                        ),
                      ),
                      if (v.transporterName != null && v.transporterName!.isNotEmpty) ...[
                        const SizedBox(width: 6),
                        Flexible(
                          child: Text(
                            '• ${v.transporterName!}',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(fontSize: 11, color: Color(0xFF64748B)),
                          ),
                        ),
                      ],
                    ],
                  ),
                ],
                if (v.address != null && v.address!.isNotEmpty) ...[
                  const SizedBox(height: 2),
                  Text(
                    v.address!,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(fontSize: 11.5, color: Color(0xFF64748B)),
                  ),
                ],
                const SizedBox(height: 10),

                // Footer Row: Item Count, Total Units, Godowns, Start Scan
                Row(
                  children: [
                    Container(
                      padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 2.5),
                      decoration: BoxDecoration(
                        color: const Color(0xFFEEF2FF),
                        borderRadius: BorderRadius.circular(6),
                      ),
                      child: Text(
                        '${v.itemCount} Items • ${v.totalQuantity.toStringAsFixed(v.totalQuantity.truncateToDouble() == v.totalQuantity ? 0 : 1)} Units',
                        style: const TextStyle(
                          fontSize: 11,
                          fontWeight: FontWeight.bold,
                          color: Color(0xFF4338CA),
                        ),
                      ),
                    ),
                    if (v.hasDualSerialItems) ...[
                      const SizedBox(width: 6),
                      Container(
                        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2.5),
                        decoration: BoxDecoration(
                          color: const Color(0xFFFAF5FF),
                          borderRadius: BorderRadius.circular(6),
                          border: Border.all(color: const Color(0xFFE9D5FF), width: 0.8),
                        ),
                        child: const Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Icon(Icons.call_split_rounded, size: 11, color: Color(0xFF7E22CE)),
                            SizedBox(width: 3),
                            Text(
                              'Dual Series',
                              style: TextStyle(
                                fontSize: 10.5,
                                fontWeight: FontWeight.bold,
                                color: Color(0xFF7E22CE),
                              ),
                            ),
                          ],
                        ),
                      ),
                    ],
                    if (v.godowns.isNotEmpty) ...[
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          '📍 ${v.godowns.join(", ")}',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(fontSize: 11, color: Color(0xFF64748B)),
                        ),
                      ),
                    ] else
                      const Spacer(),
                    const SizedBox(width: 8),
                    if (v.items.isNotEmpty && v.items.every((it) => !_isItemScanRequired(it))) ...[
                      InkWell(
                        onTap: anyOpening ? null : () => _markNoSerialBillDone(v),
                        borderRadius: BorderRadius.circular(6),
                        child: Container(
                          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
                          decoration: BoxDecoration(
                            color: const Color(0xFF059669),
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: const Row(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Icon(Icons.check_circle_outline_rounded, size: 12, color: Colors.white),
                              SizedBox(width: 4),
                              Text(
                                'Mark Done (No Scan)',
                                style: TextStyle(
                                  color: Colors.white,
                                  fontSize: 11,
                                  fontWeight: FontWeight.bold,
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ] else
                      InkWell(
                      onTap: anyOpening ? null : () => _openOutwardScan(v),
                      borderRadius: BorderRadius.circular(6),
                      child: Container(
                        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
                        decoration: BoxDecoration(
                          color: isOpening
                              ? const Color(0xFF6366F1)
                              : const Color(0xFF4F46E5),
                          borderRadius: BorderRadius.circular(6),
                        ),
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            if (isOpening) ...[
                              const SizedBox(
                                width: 12,
                                height: 12,
                                child: CircularProgressIndicator(
                                  strokeWidth: 2,
                                  color: Colors.white,
                                ),
                              ),
                              const SizedBox(width: 6),
                              const Text(
                                'Opening...',
                                style: TextStyle(
                                  color: Colors.white,
                                  fontSize: 11,
                                  fontWeight: FontWeight.bold,
                                ),
                              ),
                            ] else ...[
                              const Icon(Icons.barcode_reader, size: 12, color: Colors.white),
                              const SizedBox(width: 4),
                              const Text(
                                'Start Scan',
                                style: TextStyle(
                                  color: Colors.white,
                                  fontSize: 11,
                                  fontWeight: FontWeight.bold,
                                ),
                              ),
                            ],
                          ],
                        ),
                      ),
                    ),
                    const SizedBox(width: 4),
                    if (isOpening)
                      const SizedBox(
                        width: 18,
                        height: 18,
                        child: Padding(
                          padding: EdgeInsets.all(2),
                          child: CircularProgressIndicator(
                            strokeWidth: 2,
                            color: Color(0xFF6366F1),
                          ),
                        ),
                      )
                    else
                      const Icon(Icons.chevron_right, size: 18, color: Color(0xFF94A3B8)),
                  ],
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Voucher Details Modal (Strictly Non-Financial)
// ---------------------------------------------------------------------------

class _VoucherDetailDialog extends StatefulWidget {
  final String voucherId;
  final TallySalesVoucher initialSummary;
  final VoidCallback onStatusChanged;

  const _VoucherDetailDialog({
    required this.voucherId,
    required this.initialSummary,
    required this.onStatusChanged,
  });

  @override
  State<_VoucherDetailDialog> createState() => _VoucherDetailDialogState();
}

class _VoucherDetailDialogState extends State<_VoucherDetailDialog> {
  final ApiService _api = ApiService();
  bool _loading = true;
  TallySalesVoucher? _detail;
  String? _error;

  @override
  void initState() {
    super.initState();
    _fetchDetail();
  }

  Future<void> _fetchDetail() async {
    try {
      final res = await _api.getTallyVoucherDetail(widget.voucherId);
      if (!mounted) return;
      setState(() {
        _detail = res;
        _loading = false;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _error = e.toString().replaceAll('Exception:', '').trim();
        _loading = false;
      });
    }
  }

  bool _isDialogItemScanRequired(TallyVoucherItem itm) => _isVoucherItemScanRequired(_api, itm);

  void _copyToOutward() async {
    final v = _detail ?? widget.initialSummary;
    final allNoSerial = v.items.isNotEmpty && v.items.every((it) => !_isDialogItemScanRequired(it));
    if (allNoSerial) {
      try {
        await _api.markTallyVoucherProcessed(
          v.id,
          processed: true,
          notes: 'Completed without serial scan (no serial-required items)',
        );
        if (!mounted) return;
        Navigator.pop(context, true);
        widget.onStatusChanged();
        TopToast.show(context, message: 'Bill ${v.voucherNumber} marked complete!', backgroundColor: const Color(0xFF059669));
      } catch (e) {
        if (mounted) {
          TopToast.show(context, message: e.toString().replaceAll('Exception:', '').trim(), backgroundColor: const Color(0xFFDC2626));
        }
      }
      return;
    }

    // Check if any items need brand selection
    final confirmed = await TallyBrandHelper.checkAndPromptBrands(
      context: context,
      voucher: v,
      api: _api,
      products: _api.cachedProducts,
    );
    if (!confirmed) return;

    if (!mounted) return;
    Navigator.pop(context, true);
    await Navigator.push(
      context,
      MaterialPageRoute(builder: (_) => OutwardScreen(fromTallyVoucher: v)),
    );
    widget.onStatusChanged();
  }

  @override
  Widget build(BuildContext context) {
    final v = _detail ?? widget.initialSummary;

    return Dialog(
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(18)),
      backgroundColor: Colors.white,
      insetPadding: const EdgeInsets.symmetric(horizontal: 16, vertical: 24),
      child: Container(
        constraints: const BoxConstraints(maxWidth: 550, maxHeight: 700),
        child: Column(
          children: [
            // Header
            Container(
              padding: const EdgeInsets.fromLTRB(20, 16, 16, 14),
              decoration: const BoxDecoration(
                color: Color(0xFF1E1B4B),
                borderRadius: BorderRadius.vertical(top: Radius.circular(18)),
              ),
              child: Row(
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          'Invoice: ${v.voucherNumber}',
                          style: const TextStyle(
                            fontFamily: 'monospace',
                            fontSize: 16,
                            fontWeight: FontWeight.bold,
                            color: Colors.white,
                          ),
                        ),
                        const SizedBox(height: 2),
                        Text(
                          'Date: ${v.voucherDate} • ${v.companyName ?? "Tally"}',
                          style: const TextStyle(fontSize: 11.5, color: Color(0xFFC7D2FE)),
                        ),
                      ],
                    ),
                  ),
                  IconButton(
                    icon: const Icon(Icons.close, color: Colors.white),
                    onPressed: () => Navigator.pop(context),
                  ),
                ],
              ),
            ),

            // Content
            Expanded(
              child: _loading
                  ? const Center(child: CircularProgressIndicator(color: Color(0xFF3C3489)))
                  : ListView(
                      padding: const EdgeInsets.all(18),
                      children: [
                        if (_error != null) ...[
                          Container(
                            padding: const EdgeInsets.all(10),
                            margin: const EdgeInsets.only(bottom: 12),
                            decoration: BoxDecoration(
                              color: const Color(0xFFFEF2F2),
                              borderRadius: BorderRadius.circular(8),
                              border: Border.all(color: const Color(0xFFFECACA)),
                            ),
                            child: Row(
                              children: [
                                const Icon(Icons.info_outline, color: Color(0xFFDC2626), size: 16),
                                const SizedBox(width: 8),
                                Expanded(
                                  child: Text(_error!, style: const TextStyle(color: Color(0xFF991B1B), fontSize: 11.5)),
                                ),
                              ],
                            ),
                          ),
                        ],
                        // Party details
                        Container(
                          padding: const EdgeInsets.all(12),
                          decoration: BoxDecoration(
                            color: const Color(0xFFF8FAFC),
                            borderRadius: BorderRadius.circular(12),
                            border: Border.all(color: const Color(0xFFE2E8F0)),
                          ),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              const Text('PARTY / CUSTOMER', style: TextStyle(fontSize: 10.5, fontWeight: FontWeight.bold, color: Color(0xFF64748B))),
                              const SizedBox(height: 4),
                              Text(v.partyName, style: const TextStyle(fontSize: 15, fontWeight: FontWeight.bold, color: Color(0xFF0F172A))),
                              if (v.address != null && v.address!.isNotEmpty) ...[
                                const SizedBox(height: 3),
                                Text(v.address!, style: const TextStyle(fontSize: 12, color: Color(0xFF475569))),
                              ],
                              if (v.stateName != null) ...[
                                const SizedBox(height: 2),
                                Text('State: ${v.stateName}', style: const TextStyle(fontSize: 11, color: Color(0xFF64748B))),
                              ],
                            ],
                          ),
                        ),
                        if ((v.vehicleNumber != null && v.vehicleNumber!.isNotEmpty) ||
                            (v.transporterName != null && v.transporterName!.isNotEmpty) ||
                            (v.deliveryNote != null && v.deliveryNote!.isNotEmpty) ||
                            (v.destination != null && v.destination!.isNotEmpty)) ...[
                          const SizedBox(height: 10),
                          Container(
                            padding: const EdgeInsets.all(12),
                            decoration: BoxDecoration(
                              color: const Color(0xFFF0F9FF),
                              borderRadius: BorderRadius.circular(12),
                              border: Border.all(color: const Color(0xFFBAE6FD)),
                            ),
                            child: Row(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                const Icon(Icons.local_shipping_rounded, color: Color(0xFF0284C7), size: 22),
                                const SizedBox(width: 10),
                                Expanded(
                                  child: Column(
                                    crossAxisAlignment: CrossAxisAlignment.start,
                                    children: [
                                      const Text(
                                        'DISPATCH / VEHICLE (FROM TALLY)',
                                        style: TextStyle(fontSize: 10, fontWeight: FontWeight.bold, color: Color(0xFF0284C7)),
                                      ),
                                      if (v.vehicleNumber != null && v.vehicleNumber!.isNotEmpty) ...[
                                        const SizedBox(height: 3),
                                        Text(
                                          'Vehicle: ${v.vehicleNumber!}',
                                          style: const TextStyle(fontSize: 13.5, fontWeight: FontWeight.bold, color: Color(0xFF0369A1)),
                                        ),
                                      ],
                                      if (v.transporterName != null && v.transporterName!.isNotEmpty) ...[
                                        const SizedBox(height: 2),
                                        Text(
                                          'Transporter: ${v.transporterName!}',
                                          style: const TextStyle(fontSize: 12, color: Color(0xFF0284C7)),
                                        ),
                                      ],
                                      if (v.deliveryNote != null && v.deliveryNote!.isNotEmpty) ...[
                                        const SizedBox(height: 2),
                                        Text(
                                          'Doc / LR No: ${v.deliveryNote!}',
                                          style: const TextStyle(fontSize: 12, color: Color(0xFF0284C7)),
                                        ),
                                      ],
                                      if (v.destination != null && v.destination!.isNotEmpty) ...[
                                        const SizedBox(height: 2),
                                        Text(
                                          'Destination: ${v.destination!}',
                                          style: const TextStyle(fontSize: 12, color: Color(0xFF0284C7)),
                                        ),
                                      ],
                                    ],
                                  ),
                                ),
                              ],
                            ),
                          ),
                        ],
                        const SizedBox(height: 14),

                        // Section Title: Inventory Items
                        Row(
                          children: [
                            const Text(
                              'Billed Inventory Items',
                              style: TextStyle(fontSize: 13, fontWeight: FontWeight.bold, color: Color(0xFF1E293B)),
                            ),
                            const Spacer(),
                            Text(
                              '${v.items.length} Lines • Non-Financial',
                              style: const TextStyle(fontSize: 11, color: Color(0xFF64748B)),
                            ),
                          ],
                        ),
                        const SizedBox(height: 8),

                        // Inventory Items List
                        ...v.items.map((itm) => _buildItemTile(itm)),
                      ],
                    ),
            ),

            // Footer action
            Container(
              padding: const EdgeInsets.all(14),
              decoration: const BoxDecoration(
                border: Border(top: BorderSide(color: Color(0xFFE2E8F0))),
              ),
              child: Row(
                children: [
                  Expanded(
                    child: OutlinedButton(
                      style: OutlinedButton.styleFrom(
                        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                        padding: const EdgeInsets.symmetric(vertical: 11),
                      ),
                      onPressed: () => Navigator.pop(context),
                      child: const Text('Close'),
                    ),
                  ),
                  const SizedBox(width: 10),
                  Expanded(
                    child: ElevatedButton.icon(
                      style: ElevatedButton.styleFrom(
                        backgroundColor: (v.items.isNotEmpty && v.items.every((it) => !_isDialogItemScanRequired(it)))
                            ? const Color(0xFF059669)
                            : const Color(0xFF1E1B4B),
                        foregroundColor: Colors.white,
                        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                        padding: const EdgeInsets.symmetric(vertical: 11),
                      ),
                      icon: Icon(
                        (v.items.isNotEmpty && v.items.every((it) => !_isDialogItemScanRequired(it)))
                            ? Icons.check_circle_outline_rounded
                            : Icons.output_rounded,
                        size: 16,
                      ),
                      label: Text(
                        (v.items.isNotEmpty && v.items.every((it) => !_isDialogItemScanRequired(it)))
                            ? 'Mark Done (No Scan)'
                            : 'Open Dispatch Scan',
                        style: const TextStyle(fontWeight: FontWeight.bold),
                      ),
                      onPressed: _copyToOutward,
                    ),
                  ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildItemTile(TallyVoucherItem itm) {
    final scanRequired = _isDialogItemScanRequired(itm);
    return Container(
      margin: const EdgeInsets.only(bottom: 8),
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: scanRequired ? Colors.white : const Color(0xFFF8FAFC),
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: const Color(0xFFE2E8F0)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      itm.itemName,
                      style: TextStyle(
                        fontSize: 13.5,
                        fontWeight: FontWeight.bold,
                        color: scanRequired ? const Color(0xFF0F172A) : const Color(0xFF64748B),
                      ),
                    ),
                    if (!scanRequired) ...[
                      const SizedBox(height: 3),
                      Container(
                        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                        decoration: BoxDecoration(
                          color: const Color(0xFFF1F5F9),
                          borderRadius: BorderRadius.circular(5),
                          border: Border.all(color: const Color(0xFFCBD5E1), width: 0.8),
                        ),
                        child: const Text(
                          'No Serial Scan Needed',
                          style: TextStyle(
                            fontSize: 10.5,
                            fontWeight: FontWeight.bold,
                            color: Color(0xFF475569),
                          ),
                        ),
                      ),
                    ] else if (itm.hasDualSerial) ...[
                      const SizedBox(height: 3),
                      Row(
                        children: [
                          Container(
                            padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                            decoration: BoxDecoration(
                              color: const Color(0xFFFAF5FF),
                              borderRadius: BorderRadius.circular(5),
                              border: Border.all(
                                color: const Color(0xFFE9D5FF),
                                width: 0.8,
                              ),
                            ),
                            child: const Row(
                              mainAxisSize: MainAxisSize.min,
                              children: [
                                Icon(
                                  Icons.call_split_rounded,
                                  size: 10.5,
                                  color: Color(0xFF7E22CE),
                                ),
                                SizedBox(width: 3),
                                Text(
                                  'Dual Unit (Indoor + Outdoor)',
                                  style: TextStyle(
                                    fontSize: 10.5,
                                    fontWeight: FontWeight.bold,
                                    color: Color(0xFF7E22CE),
                                  ),
                                ),
                              ],
                            ),
                          ),
                        ],
                      ),
                    ],
                  ],
                ),
              ),
              const SizedBox(width: 8),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                decoration: BoxDecoration(
                  color: const Color(0xFFEEF2FF),
                  borderRadius: BorderRadius.circular(6),
                ),
                child: Text(
                  itm.rawQtyText ?? '${itm.quantity.toStringAsFixed(itm.quantity.truncateToDouble() == itm.quantity ? 0 : 1)} ${itm.uom ?? "Units"}',
                  style: const TextStyle(
                    fontSize: 12,
                    fontWeight: FontWeight.bold,
                    color: Color(0xFF4338CA),
                  ),
                ),
              ),
            ],
          ),
          if (itm.godownName != null && itm.godownName!.isNotEmpty) ...[
            const SizedBox(height: 6),
            Row(
              children: [
                const Icon(Icons.location_on_outlined, size: 13, color: Color(0xFF059669)),
                const SizedBox(width: 3),
                Text(
                  'Godown: ${itm.godownName}',
                  style: const TextStyle(fontSize: 11.5, color: Color(0xFF059669), fontWeight: FontWeight.w600),
                ),
                if (itm.batchName != null && itm.batchName!.isNotEmpty) ...[
                  const SizedBox(width: 8),
                  Text(
                    '• Batch: ${itm.batchName}',
                    style: const TextStyle(fontSize: 11.5, color: Color(0xFF64748B)),
                  ),
                ],
              ],
            ),
          ],
        ],
      ),
    );
  }
}
