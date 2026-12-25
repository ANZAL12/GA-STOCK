import 'dart:async';
import 'dart:typed_data';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart' show rootBundle, Clipboard, ClipboardData;
import 'package:pdf/pdf.dart';
import 'package:pdf/widgets.dart' as pw;
import 'package:printing/printing.dart';
import '../services/api_service.dart';
import '../models/models.dart';
import '../widgets/responsive_utils.dart';
import '../widgets/top_toast.dart';
import '../widgets/uppercase_formatter.dart';
import '../widgets/office_pc_confirm_dialog.dart';
import '../widgets/search_matcher.dart';

// ─────────────────────────────────────────────────────────────────────────────
//  PrintBillScreen – list bills and print/share as PDF
// ─────────────────────────────────────────────────────────────────────────────

class PrintBillScreen extends StatefulWidget {
  const PrintBillScreen({super.key});

  @override
  State<PrintBillScreen> createState() => _PrintBillScreenState();
}

class _PrintBillScreenState extends State<PrintBillScreen> {
  final ApiService _api = ApiService();
  final TextEditingController _searchCtrl = TextEditingController();

  List<BillListItem> _bills = [];
  bool _loading = true;
  String? _error;

  // 30-second cooldown tracking per billNumber
  final Map<String, int> _printCooldowns = {};
  Timer? _listCooldownTimer;

  @override
  void initState() {
    super.initState();
    final cached = _api.cachedBills;
    if (cached != null && cached.isNotEmpty) {
      _bills = List<BillListItem>.from(cached);
      _loading = false;
    }
    _loadBills();
  }

  @override
  void dispose() {
    _listCooldownTimer?.cancel();
    _searchCtrl.dispose();
    super.dispose();
  }

  void _startListCooldown(String billNumber) {
    setState(() {
      _printCooldowns[billNumber] = 30;
    });
    _listCooldownTimer?.cancel();
    _listCooldownTimer = Timer.periodic(const Duration(seconds: 1), (timer) {
      if (!mounted) {
        timer.cancel();
        return;
      }
      setState(() {
        final toRemove = <String>[];
        for (final entry in _printCooldowns.entries) {
          if (entry.value <= 1) {
            toRemove.add(entry.key);
          } else {
            _printCooldowns[entry.key] = entry.value - 1;
          }
        }
        for (final k in toRemove) {
          _printCooldowns.remove(k);
        }
        if (_printCooldowns.isEmpty) {
          timer.cancel();
        }
      });
    });
  }

  Future<void> _loadBills({String? search, bool forceRefresh = false}) async {
    if (_bills.isEmpty) {
      setState(() {
        _loading = true;
        _error = null;
      });
    }
    try {
      final bills = await _api.listBills(search: search, forceRefresh: forceRefresh);
      if (mounted) setState(() { _bills = bills; _loading = false; });
    } catch (e) {
      if (mounted) setState(() { _error = e.toString(); _loading = false; });
    }
  }

  void _onSearch(String value) => _loadBills(search: value.trim().isEmpty ? null : value.trim());

  // ── Open detail then trigger print/share ──────────────────────────────────
  Future<void> _openBill(BillListItem item) async {
    // Navigate to detail screen which handles pdf preview
    await Navigator.push(
      context,
      MaterialPageRoute(builder: (_) => BillDetailScreen(billNumber: item.billNumber, isCancelled: item.isCancelled)),
    );
  }

  Future<void> _printBillToOfficePc(String billNumber, {bool isCancelled = false}) async {
    final cd = _printCooldowns[billNumber] ?? 0;
    if (cd > 0) {
      TopToast.show(
        context,
        message: 'Please wait ${cd}s before printing Bill #$billNumber again.',
        backgroundColor: const Color(0xFFD97706),
        icon: Icons.hourglass_top_rounded,
      );
      return;
    }

    final confirmed = await confirmOfficePcPrint(
      context,
      title: isCancelled ? 'Print CANCELLED Bill on Office PC' : 'Print on Office PC',
      message: isCancelled
          ? 'Notice: Bill #$billNumber was CANCELLED.\n\nAre you sure you want to send this CANCELLED voucher to the Office PC printer?'
          : 'Are you sure you want to send Bill #$billNumber to the Office PC printer?',
      documentName: 'Bill #$billNumber${isCancelled ? ' (CANCELLED)' : ''}',
    );
    if (!confirmed || !mounted) return;

    _startListCooldown(billNumber);

    TopToast.show(
      context,
      message: 'Sending Bill #$billNumber to Office PC Printer...',
      backgroundColor: const Color(0xFF3C3489),
      icon: Icons.print_rounded,
    );
    try {
      final res = await _api.printBill(billNumber: billNumber, isCancelled: isCancelled);
      if (mounted) {
        TopToast.show(
          context,
          message: res['message'] ?? 'Bill #$billNumber sent to Office PC!',
          backgroundColor: const Color(0xFF059669),
          icon: Icons.check_circle_rounded,
        );
      }
    } catch (e) {
      if (mounted) {
        TopToast.show(
          context,
          message: 'Print failed: ${e.toString().replaceAll('Exception: ', '')}',
          backgroundColor: const Color(0xFFEF4444),
          icon: Icons.error_outline_rounded,
        );
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFFF8FAFC),
      appBar: AppBar(
        toolbarHeight: context.isTablet ? 68 : 56,
        backgroundColor: Colors.white,
        elevation: 0,
        title: Text(
          'Print / Export Bill',
          style: TextStyle(
            color: const Color(0xFF0F172A),
            fontSize: context.isTablet ? 19 : 16,
            fontWeight: FontWeight.bold,
          ),
        ),
        iconTheme: const IconThemeData(color: Color(0xFF0F172A)),
      ),
      body: Column(
        children: [
          // Search bar
          Padding(
            padding: EdgeInsets.fromLTRB(
              context.isTablet ? 24 : 16,
              12,
              context.isTablet ? 24 : 16,
              context.isTablet ? 8 : 4,
            ),
            child: TextField(
              controller: _searchCtrl,
              textCapitalization: TextCapitalization.characters,
              inputFormatters: const [UpperCaseTextFormatter()],
              onChanged: _onSearch,
              style: TextStyle(fontSize: context.isTablet ? 16 : 14),
              decoration: InputDecoration(
                hintText: 'Search by bill number or shop…',
                hintStyle: TextStyle(color: const Color(0xFF94A3B8), fontSize: context.isTablet ? 15 : 13),
                prefixIcon: Icon(Icons.search, size: context.isTablet ? 24 : 20, color: const Color(0xFF94A3B8)),
                suffixIcon: _searchCtrl.text.isNotEmpty
                    ? IconButton(
                        icon: Icon(Icons.clear, size: context.isTablet ? 22 : 18),
                        onPressed: () {
                          _searchCtrl.clear();
                          _loadBills();
                        },
                      )
                    : null,
                filled: true,
                fillColor: Colors.white,
                border: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(context.isTablet ? 14 : 12),
                  borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                ),
                enabledBorder: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(context.isTablet ? 14 : 12),
                  borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                ),
                focusedBorder: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(context.isTablet ? 14 : 12),
                  borderSide: const BorderSide(color: Color(0xFF3C3489), width: 1.5),
                ),
                contentPadding: EdgeInsets.symmetric(
                  horizontal: context.isTablet ? 18 : 14,
                  vertical: context.isTablet ? 14 : 10,
                ),
              ),
            ),
          ),

          // List
          Expanded(child: _buildBody()),
        ],
      ),
    );
  }

  Widget _buildBody() {
    if (_loading) {
      return const Center(child: CircularProgressIndicator(color: Color(0xFF3C3489)));
    }
    if (_error != null) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(Icons.error_outline, color: Color(0xFFE11D48), size: 48),
            const SizedBox(height: 12),
            Text(_error!, style: const TextStyle(color: Color(0xFF64748B), fontSize: 13), textAlign: TextAlign.center),
            const SizedBox(height: 12),
            ElevatedButton.icon(
              onPressed: _loadBills,
              icon: const Icon(Icons.refresh, size: 16),
              label: const Text('Retry'),
              style: ElevatedButton.styleFrom(backgroundColor: const Color(0xFF3C3489), foregroundColor: Colors.white),
            ),
          ],
        ),
      );
    }
    if (_bills.isEmpty) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(Icons.receipt_long_outlined, size: 56, color: Colors.grey.shade300),
            const SizedBox(height: 12),
            const Text('No bills found', style: TextStyle(color: Color(0xFF94A3B8), fontSize: 14)),
          ],
        ),
      );
    }
    return RefreshIndicator(
      onRefresh: () => _loadBills(search: _searchCtrl.text.trim().isEmpty ? null : _searchCtrl.text.trim(), forceRefresh: true),
      child: ListView.builder(
        padding: EdgeInsets.symmetric(
          horizontal: context.isTablet ? 24 : 16,
          vertical: context.isTablet ? 12 : 8,
        ),
        itemCount: _bills.length,
        itemBuilder: (ctx, i) => _buildBillCard(_bills[i]),
      ),
    );
  }

  Widget _buildBillCard(BillListItem bill) {
    return GestureDetector(
      onTap: () => _openBill(bill),
      child: Container(
        margin: EdgeInsets.only(bottom: context.isTablet ? 12 : 10),
        padding: EdgeInsets.all(context.isTablet ? 18 : 14),
        decoration: BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.circular(context.isTablet ? 16 : 14),
          border: Border.all(color: bill.isCancelled ? const Color(0xFFFECACA) : const Color(0xFFE2E8F0)),
          boxShadow: [
            BoxShadow(
              color: Colors.black.withValues(alpha: 0.03),
              blurRadius: 6,
              offset: const Offset(0, 2),
            ),
          ],
        ),
        child: Row(
          children: [
            Container(
              width: context.isTablet ? 54 : 44,
              height: context.isTablet ? 54 : 44,
              decoration: BoxDecoration(
                color: bill.isCancelled ? const Color(0xFFFEF2F2) : const Color(0xFFEEF2FF),
                borderRadius: BorderRadius.circular(context.isTablet ? 14 : 12),
              ),
              child: Icon(
                bill.isCancelled ? Icons.block_rounded : Icons.receipt_long,
                color: bill.isCancelled ? const Color(0xFFDC2626) : const Color(0xFF3C3489),
                size: context.isTablet ? 26 : 22,
              ),
            ),
            SizedBox(width: context.isTablet ? 16 : 12),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Flexible(
                        child: Text(
                          bill.billNumber,
                          style: TextStyle(
                            fontSize: context.isTablet ? 17 : 14,
                            fontWeight: FontWeight.bold,
                            color: bill.isCancelled ? const Color(0xFF991B1B) : const Color(0xFF0F172A),
                          ),
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                      if (bill.isCancelled) ...[
                        const SizedBox(width: 6),
                        Container(
                          padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1.5),
                          decoration: BoxDecoration(
                            color: const Color(0xFFFEE2E2),
                            borderRadius: BorderRadius.circular(4),
                            border: Border.all(color: const Color(0xFFFCA5A5)),
                          ),
                          child: const Text(
                            'CANCELLED',
                            style: TextStyle(
                              fontSize: 9,
                              fontWeight: FontWeight.bold,
                              color: Color(0xFFDC2626),
                              letterSpacing: 0.2,
                            ),
                          ),
                        ),
                      ],
                    ],
                  ),
                  const SizedBox(height: 2),
                  Text(
                    bill.shopCity.trim().isNotEmpty ? '${bill.shopName} • ${bill.shopCity.trim()}' : bill.shopName,
                    style: TextStyle(
                      fontSize: context.isTablet ? 14 : 12,
                      color: const Color(0xFF64748B),
                    ),
                    overflow: TextOverflow.ellipsis,
                  ),
                  SizedBox(height: context.isTablet ? 6 : 4),
                  Row(
                    children: [
                      if (bill.isCancelled) ...[
                        _chip('CANCELLED', const Color(0xFFDC2626), const Color(0xFFFEE2E2)),
                        const SizedBox(width: 6),
                      ],
                      _chip('${bill.totalUnits} units', const Color(0xFF059669), const Color(0xFFECFDF5)),
                      const SizedBox(width: 6),
                      _chip(bill.transactionDate, const Color(0xFF3C3489), const Color(0xFFEEF2FF)),
                    ],
                  ),
                  if (bill.modelsSummary.isNotEmpty) ...[
                    SizedBox(height: context.isTablet ? 6 : 4),
                    Text(
                      bill.modelsSummary.join(', '),
                      style: TextStyle(
                        fontSize: context.isTablet ? 13 : 11,
                        color: const Color(0xFF94A3B8),
                      ),
                      overflow: TextOverflow.ellipsis,
                      maxLines: 1,
                    ),
                  ],
                ],
              ),
            ),
            if ((_printCooldowns[bill.billNumber] ?? 0) > 0)
              Container(
                margin: const EdgeInsets.symmetric(horizontal: 4),
                padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                decoration: BoxDecoration(
                  color: const Color(0xFFF1F5F9),
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(color: const Color(0xFFCBD5E1)),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    const Icon(Icons.hourglass_top_rounded, size: 13, color: Color(0xFF64748B)),
                    const SizedBox(width: 4),
                    Text(
                      '${_printCooldowns[bill.billNumber]}s',
                      style: const TextStyle(
                        fontSize: 12,
                        fontWeight: FontWeight.bold,
                        color: Color(0xFF64748B),
                      ),
                    ),
                  ],
                ),
              )
            else
              IconButton(
                icon: Icon(
                  Icons.print_rounded,
                  color: bill.isCancelled ? const Color(0xFF94A3B8) : const Color(0xFF3C3489),
                  size: context.isTablet ? 26 : 22,
                ),
                tooltip: bill.isCancelled ? 'Print Cancelled Bill to Office PC' : 'Print to Office PC',
                onPressed: () => _printBillToOfficePc(bill.billNumber, isCancelled: bill.isCancelled),
              ),
          ],
        ),
      ),
    );
  }

  Widget _chip(String label, Color text, Color bg) {
    return Container(
      padding: EdgeInsets.symmetric(
        horizontal: context.isTablet ? 10 : 7,
        vertical: context.isTablet ? 4 : 2,
      ),
      decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(6)),
      child: Text(
        label,
        style: TextStyle(
          fontSize: context.isTablet ? 12 : 10,
          fontWeight: FontWeight.w600,
          color: text,
        ),
      ),
    );
  }
}

// ─────────────────────────────────────────────────────────────────────────────
//  BillDetailScreen – preview and print a single bill as PDF
// ─────────────────────────────────────────────────────────────────────────────

class BillDetailScreen extends StatefulWidget {
  final String billNumber;
  final bool? isCancelled;
  const BillDetailScreen({super.key, required this.billNumber, this.isCancelled});

  @override
  State<BillDetailScreen> createState() => _BillDetailScreenState();
}

class _BillDetailScreenState extends State<BillDetailScreen> {
  final ApiService _api = ApiService();
  BillDetail? _detail;
  bool _loading = true;
  String? _error;

  // Office PC Print State
  bool _isPrintingToOfficePc = false;
  List<Map<String, dynamic>> _officePrinters = [];
  String? _selectedOfficePrinter;

  // 30-second cooldown timer
  int _printCooldownSeconds = 0;
  Timer? _cooldownTimer;

  // Brand grouping & serial filter state
  String _serialSearchQuery = '';
  final Set<String> _collapsedBrands = {};

  @override
  void initState() {
    super.initState();
    _load();
    _loadOfficePrinters();
  }

  @override
  void dispose() {
    _cooldownTimer?.cancel();
    super.dispose();
  }

  void _startPrintCooldown() {
    setState(() => _printCooldownSeconds = 30);
    _cooldownTimer?.cancel();
    _cooldownTimer = Timer.periodic(const Duration(seconds: 1), (timer) {
      if (!mounted) {
        timer.cancel();
        return;
      }
      if (_printCooldownSeconds <= 1) {
        timer.cancel();
        setState(() => _printCooldownSeconds = 0);
      } else {
        setState(() => _printCooldownSeconds--);
      }
    });
  }

  Future<void> _load() async {
    setState(() { _loading = true; _error = null; });
    try {
      final d = await _api.getBillDetail(widget.billNumber, isCancelled: widget.isCancelled);
      if (mounted) setState(() { _detail = d; _loading = false; });
    } catch (e) {
      if (mounted) setState(() { _error = e.toString(); _loading = false; });
    }
  }

  Future<void> _loadOfficePrinters() async {
    try {
      final res = await _api.getOfficePrinters();
      final List raw = res['printers'] ?? [];
      final printers = raw.map((p) => Map<String, dynamic>.from(p as Map)).toList();
      final def = res['default_printer'] as String?;
      if (mounted) {
        setState(() {
          _officePrinters = printers;
          _selectedOfficePrinter = def ?? (printers.isNotEmpty ? printers.first['name'] as String? : null);
        });
      }
    } catch (_) {}
  }

  Future<void> _printToOfficePc() async {
    if (_printCooldownSeconds > 0 || _isPrintingToOfficePc) {
      TopToast.show(
        context,
        message: 'Please wait ${_printCooldownSeconds}s before printing again.',
        backgroundColor: const Color(0xFFD97706),
        icon: Icons.hourglass_top_rounded,
      );
      return;
    }

    final isCancelled = _detail?.isCancelled ?? false;
    final confirmed = await confirmOfficePcPrint(
      context,
      title: isCancelled ? 'Print CANCELLED Challan on Office PC' : 'Print on Office PC',
      message: isCancelled
          ? 'Notice: Challan #${widget.billNumber} has been CANCELLED.\n\nAre you sure you want to send this CANCELLED voucher to the Office PC printer?'
          : 'Are you sure you want to print Challan #${widget.billNumber} on the Office PC printer?',
      documentName: 'Challan #${widget.billNumber}${isCancelled ? ' (CANCELLED)' : ''}',
      printerName: _selectedOfficePrinter ?? 'Default Office PC Printer',
    );
    if (!confirmed || !mounted) return;

    _startPrintCooldown();
    setState(() => _isPrintingToOfficePc = true);
    TopToast.show(
      context,
      message: 'Sending Challan #${widget.billNumber} to Office PC Printer...',
      backgroundColor: const Color(0xFF3C3489),
      icon: Icons.print_rounded,
    );
    try {
      final Map<String, dynamic> res;
      if (_detail != null) {
        final doc = await _buildPdf(_detail!);
        final bytes = await doc.save();
        res = await _api.printRawPdf(
          pdfBytes: bytes,
          printerName: _selectedOfficePrinter,
          jobName: 'Challan ${widget.billNumber}',
        );
      } else {
        res = await _api.printBill(
          billNumber: widget.billNumber,
          printerName: _selectedOfficePrinter,
          isCancelled: widget.isCancelled,
        );
      }
      if (mounted) {
        setState(() => _isPrintingToOfficePc = false);
        TopToast.show(
          context,
          message: res['message'] ?? 'Printed on Office PC Printer!',
          backgroundColor: const Color(0xFF059669),
          icon: Icons.check_circle_rounded,
        );
      }
    } catch (e) {
      if (mounted) {
        setState(() => _isPrintingToOfficePc = false);
        TopToast.show(
          context,
          message: 'Print failed: ${e.toString().replaceAll('Exception: ', '')}',
          backgroundColor: const Color(0xFFEF4444),
          icon: Icons.error_outline_rounded,
        );
      }
    }
  }

  // For test verification
  Future<pw.Document> buildPdfForTesting(BillDetail bill) => _buildPdf(bill);

  // Build the PDF document from BillDetail - exact match to admin dashboard generateBillPdf
  Future<pw.Document> _buildPdf(BillDetail bill) async {
    final doc = pw.Document();

    pw.MemoryImage? logoImage;
    try {
      final bytes = await rootBundle.load('assets/images/logo.png');
      logoImage = pw.MemoryImage(bytes.buffer.asUint8List(bytes.offsetInBytes, bytes.lengthInBytes));
    } catch (_) {}

      doc.addPage(
        pw.MultiPage(
          pageTheme: pw.PageTheme(
            pageFormat: PdfPageFormat.a4,
            margin: const pw.EdgeInsets.all(12 * PdfPageFormat.mm),
            buildBackground: (ctx) => bill.isCancelled ? _pdfWatermark() : pw.SizedBox(),
          ),
          footer: (ctx) => _pdfFooter(ctx, bill),
          build: (ctx) => [
            _pdfHeader(bill, logoImage),
            pw.SizedBox(height: 4 * PdfPageFormat.mm),
            _pdfModelsTable(bill),
            pw.SizedBox(height: 5 * PdfPageFormat.mm),
            ..._pdfSerialsWidgets(bill),
            pw.SizedBox(height: 5 * PdfPageFormat.mm),
            _pdfSignatureBlock(),
          ],
        ),
      );
      return doc;
  }

  pw.Widget _pdfWatermark() {
    return pw.FullPage(
      ignoreMargins: true,
      child: pw.Center(
        child: pw.Transform.rotate(
          angle: -0.5236,
          child: pw.Container(
            padding: const pw.EdgeInsets.symmetric(horizontal: 24, vertical: 12),
            decoration: pw.BoxDecoration(
              border: pw.Border.all(
                color: const PdfColor(0.86, 0.15, 0.15, 0.16),
                width: 5,
              ),
              borderRadius: const pw.BorderRadius.all(pw.Radius.circular(12)),
            ),
            child: pw.Text(
              'CANCELLED',
              style: pw.TextStyle(
                fontSize: 68,
                fontWeight: pw.FontWeight.bold,
                color: const PdfColor(0.86, 0.15, 0.15, 0.16),
                letterSpacing: 8,
              ),
            ),
          ),
        ),
      ),
    );
  }

  // ── PDF widgets ─────────────────────────────────────────────────────────

  pw.Widget _pdfHeader(BillDetail bill, pw.MemoryImage? logoImage) {
    const black = PdfColors.black;

    final destinationVal = (bill.destination != null && bill.destination!.trim().isNotEmpty)
        ? bill.destination!.trim()
        : (bill.shopCity.trim().isNotEmpty ? bill.shopCity.trim() : bill.shopName);

    final rawRef = (bill.deliveryReference ?? '').trim();
    final isRefBillNo = rawRef.toLowerCase() == bill.billNumber.trim().toLowerCase() ||
        rawRef.toLowerCase().startsWith('tally:');
    final vehicleVal = (bill.vehicleNumber != null && bill.vehicleNumber!.trim().isNotEmpty)
        ? bill.vehicleNumber!.trim()
        : ((!isRefBillNo && rawRef.isNotEmpty) ? rawRef : 'Direct / Local');

    const lineWidth = 0.25 * PdfPageFormat.mm;

    return pw.Container(
      decoration: pw.BoxDecoration(
        border: pw.Border.all(color: black, width: lineWidth),
      ),
      child: pw.Column(
        crossAxisAlignment: pw.CrossAxisAlignment.stretch,
        children: [
          // Title Banner
          pw.Container(
            padding: const pw.EdgeInsets.symmetric(vertical: 4),
            decoration: const pw.BoxDecoration(
              border: pw.Border(
                bottom: pw.BorderSide(color: black, width: lineWidth),
              ),
            ),
            child: pw.Column(
              children: [
                pw.Text(
                  bill.isCancelled ? 'DELIVERY CHALLAN [CANCELLED]' : 'DELIVERY CHALLAN',
                  style: pw.TextStyle(
                    fontSize: 12,
                    fontWeight: pw.FontWeight.bold,
                    color: bill.isCancelled ? PdfColors.red900 : black,
                  ),
                ),
                pw.SizedBox(height: 1.5),
                pw.Text(
                  bill.isCancelled
                      ? '(THIS BILL HAS BEEN CANCELLED - RETURN SCAN PENDING)'
                      : '(CENTRAL WAREHOUSE OUTWARD DISPATCH / STOCK TRANSFER VOUCHER)',
                  style: pw.TextStyle(
                    fontSize: 7.5,
                    fontWeight: bill.isCancelled ? pw.FontWeight.bold : pw.FontWeight.normal,
                    color: bill.isCancelled ? PdfColors.red800 : black,
                  ),
                ),
              ],
            ),
          ),
          // Split Row: Consignor/Consignee (left) vs Voucher Meta (right)
          pw.Table(
            border: const pw.TableBorder(
              verticalInside: pw.BorderSide(color: black, width: lineWidth),
            ),
            columnWidths: const {
              0: pw.FlexColumnWidth(98),
              1: pw.FlexColumnWidth(88),
            },
            children: [
              pw.TableRow(
                children: [
                  // Left Column: Consignor & Consignee
                  pw.Column(
                    crossAxisAlignment: pw.CrossAxisAlignment.stretch,
                    children: [
                      // Consignor / Dispatcher
                      pw.Container(
                        padding: const pw.EdgeInsets.fromLTRB(6, 4, 6, 4),
                        decoration: const pw.BoxDecoration(
                          border: pw.Border(
                            bottom: pw.BorderSide(color: black, width: lineWidth),
                          ),
                        ),
                        child: pw.Column(
                          crossAxisAlignment: pw.CrossAxisAlignment.start,
                          children: [
                            pw.Text(
                              'Consignor / Dispatcher:',
                              style: pw.TextStyle(
                                fontSize: 7,
                                fontWeight: pw.FontWeight.bold,
                                color: black,
                              ),
                            ),
                            pw.SizedBox(height: 3),
                            pw.Row(
                              crossAxisAlignment: pw.CrossAxisAlignment.center,
                              children: [
                                if (logoImage != null)
                                  pw.Container(
                                    width: 34,
                                    height: 34,
                                    margin: const pw.EdgeInsets.only(right: 7),
                                    child: pw.Image(logoImage),
                                  ),
                                pw.Expanded(
                                  child: pw.Column(
                                    crossAxisAlignment: pw.CrossAxisAlignment.start,
                                    children: [
                                      pw.Text(
                                        'GLOBAL LOGISTICS',
                                        style: pw.TextStyle(
                                          fontSize: 10.5,
                                          fontWeight: pw.FontWeight.bold,
                                          color: black,
                                        ),
                                      ),
                                      pw.SizedBox(height: 1),
                                      pw.Text(
                                        'Central Warehouse & Distribution',
                                        style: const pw.TextStyle(fontSize: 7.2, color: black),
                                      ),
                                      pw.Text(
                                        'Stock Management & Automated Serial Register',
                                        style: const pw.TextStyle(fontSize: 7.2, color: black),
                                      ),
                                    ],
                                  ),
                                ),
                              ],
                            ),
                          ],
                        ),
                      ),
                      // Consignee / Buyer (Dispatch To)
                      pw.Padding(
                        padding: const pw.EdgeInsets.fromLTRB(6, 4, 6, 4),
                        child: pw.Column(
                          crossAxisAlignment: pw.CrossAxisAlignment.start,
                          children: [
                            pw.Text(
                              'Consignee / Buyer (Dispatch To):',
                              style: pw.TextStyle(
                                fontSize: 7,
                                fontWeight: pw.FontWeight.bold,
                                color: black,
                              ),
                            ),
                            pw.SizedBox(height: 2),
                            pw.Text(
                              bill.shopName,
                              style: pw.TextStyle(
                                fontSize: 9,
                                fontWeight: pw.FontWeight.bold,
                                color: black,
                              ),
                            ),
                            if (bill.shopGstin != null && bill.shopGstin!.trim().isNotEmpty) ...[
                              pw.SizedBox(height: 1),
                              pw.Text(
                                'GSTIN / UIN: ${bill.shopGstin!.trim()}',
                                style: pw.TextStyle(
                                  fontSize: 7.2,
                                  fontWeight: pw.FontWeight.bold,
                                  color: black,
                                ),
                              ),
                            ],
                            if (bill.shopAddress != null && bill.shopAddress!.trim().isNotEmpty) ...[
                              pw.SizedBox(height: 1),
                              pw.Text(
                                'Address: ${bill.shopAddress!.trim()}',
                                style: const pw.TextStyle(fontSize: 7.2, color: black),
                              ),
                            ],
                            if (bill.shopCity.trim().isNotEmpty ||
                                (bill.shopState != null && bill.shopState!.trim().isNotEmpty) ||
                                (bill.shopPincode != null && bill.shopPincode!.trim().isNotEmpty)) ...[
                              pw.SizedBox(height: 1),
                              pw.Text(
                                'Location: ${[
                                  if (bill.shopCity.trim().isNotEmpty) bill.shopCity.trim(),
                                  if (bill.shopState != null && bill.shopState!.trim().isNotEmpty) bill.shopState!.trim(),
                                  if (bill.shopPincode != null && bill.shopPincode!.trim().isNotEmpty) bill.shopPincode!.trim(),
                                ].join(', ')}',
                                style: const pw.TextStyle(fontSize: 7.2, color: black),
                              ),
                            ],
                            if ((bill.shopPhone != null && bill.shopPhone!.trim().isNotEmpty) ||
                                (bill.shopContactPerson != null && bill.shopContactPerson!.trim().isNotEmpty)) ...[
                              pw.SizedBox(height: 1),
                              pw.Text(
                                [
                                  if (bill.shopPhone != null && bill.shopPhone!.trim().isNotEmpty) 'Ph: ${bill.shopPhone!.trim()}',
                                  if (bill.shopContactPerson != null && bill.shopContactPerson!.trim().isNotEmpty) 'Contact: ${bill.shopContactPerson!.trim()}',
                                ].join(' | '),
                                style: const pw.TextStyle(fontSize: 7.2, color: black),
                              ),
                            ],
                            if (bill.remarks != null && bill.remarks!.trim().isNotEmpty) ...[
                              pw.SizedBox(height: 1),
                              pw.Text(
                                'Remarks: ${bill.remarks!.trim()}',
                                style: const pw.TextStyle(fontSize: 7.2, color: black),
                              ),
                            ],
                          ],
                        ),
                      ),
                    ],
                  ),
                  // Right Column: Voucher Details
                  pw.Padding(
                    padding: const pw.EdgeInsets.fromLTRB(7, 4, 6, 4),
                    child: pw.Column(
                      crossAxisAlignment: pw.CrossAxisAlignment.start,
                      children: [
                        _pdfMetaRow('Challan / Bill No.:', bill.billNumber, boldVal: true),
                        if (bill.isCancelled)
                          _pdfMetaRow('Voucher Status:', 'CANCELLED', boldVal: true, valColor: PdfColors.red900),
                        _pdfMetaRow('Dated:', bill.transactionDate, boldVal: true),
                        _pdfMetaRow('Dispatched By:', bill.dispatchedByName, boldVal: true),
                        if (bill.isCancelled && bill.cancelledByName != null && bill.cancelledByName!.isNotEmpty)
                          _pdfMetaRow('Cancelled By:', bill.cancelledByName!, boldVal: true, valColor: PdfColors.red900),
                        if (bill.isCancelled && bill.cancelReason != null && bill.cancelReason!.isNotEmpty)
                          _pdfMetaRow('Cancel Reason:', bill.cancelReason!, boldVal: false, valColor: PdfColors.red900),
                        _pdfMetaRow('Vehicle / Reg No.:', vehicleVal, boldVal: true),
                        if (bill.transporterName != null && bill.transporterName!.trim().isNotEmpty)
                          _pdfMetaRow('Transporter:', bill.transporterName!.trim(), boldVal: false),
                        if (bill.deliveryNote != null && bill.deliveryNote!.trim().isNotEmpty)
                          _pdfMetaRow('Delivery Note / LR:', bill.deliveryNote!.trim(), boldVal: false),
                        _pdfMetaRow('Mode of Transport:', 'Road / Local Delivery', boldVal: false),
                        _pdfMetaRow('Destination:', destinationVal, boldVal: false),
                      ],
                    ),
                  ),
                ],
              ),
            ],
          ),
        ],
      ),
    );
  }

  pw.Widget _pdfMetaRow(String label, String value, {bool boldVal = true, PdfColor? valColor}) {
    return pw.Padding(
      padding: const pw.EdgeInsets.symmetric(vertical: 1.6),
      child: pw.Row(
        crossAxisAlignment: pw.CrossAxisAlignment.start,
        children: [
          pw.SizedBox(
            width: 78,
            child: pw.Text(
              label,
              style: const pw.TextStyle(fontSize: 7.5, color: PdfColors.black),
            ),
          ),
          pw.Expanded(
            child: pw.Text(
              value,
              style: pw.TextStyle(
                fontSize: 7.8,
                fontWeight: boldVal ? pw.FontWeight.bold : pw.FontWeight.normal,
                color: valColor ?? PdfColors.black,
              ),
            ),
          ),
        ],
      ),
    );
  }

  pw.Widget _tableCell(
    String text, {
    bool bold = false,
    pw.Alignment align = pw.Alignment.centerLeft,
  }) {
    return pw.Container(
      alignment: align,
      padding: const pw.EdgeInsets.symmetric(horizontal: 4, vertical: 3),
      child: pw.Text(
        text,
        style: pw.TextStyle(
          fontSize: 8,
          fontWeight: bold ? pw.FontWeight.bold : pw.FontWeight.normal,
          color: PdfColors.black,
        ),
      ),
    );
  }

  pw.Widget _pdfModelsTable(BillDetail bill) {
    const headerBg = PdfColor.fromInt(0xFFF2F2F2);
    const outerW = 0.25 * PdfPageFormat.mm;
    const innerW = 0.2 * PdfPageFormat.mm;
    const border = pw.TableBorder(
      top: pw.BorderSide(color: PdfColors.black, width: outerW),
      bottom: pw.BorderSide(color: PdfColors.black, width: outerW),
      left: pw.BorderSide(color: PdfColors.black, width: outerW),
      right: pw.BorderSide(color: PdfColors.black, width: outerW),
      horizontalInside: pw.BorderSide(color: PdfColors.black, width: innerW),
      verticalInside: pw.BorderSide(color: PdfColors.black, width: innerW),
    );

    final rows = <pw.TableRow>[
      // Table Header
      pw.TableRow(
        decoration: const pw.BoxDecoration(color: headerBg),
        children: [
          _tableCell('SI No.', bold: true, align: pw.Alignment.center),
          _tableCell('Brand', bold: true),
          _tableCell('Model', bold: true),
          _tableCell('Description / Specification', bold: true),
          _tableCell('Quantity', bold: true, align: pw.Alignment.centerRight),
        ],
      ),
      // Batches
      ...bill.batches.asMap().entries.map((e) {
        final b = e.value;
        return pw.TableRow(
          children: [
            _tableCell('${e.key + 1}', align: pw.Alignment.center),
            _tableCell(b.brand, bold: true),
            _tableCell(b.model, bold: true),
            _tableCell(b.productName.isNotEmpty ? b.productName : '-'),
            _tableCell('${b.quantity} Units', align: pw.Alignment.centerRight, bold: true),
          ],
        );
      }),
      // Total Row
      pw.TableRow(
        decoration: const pw.BoxDecoration(color: headerBg),
        children: [
          _tableCell(''),
          _tableCell('TOTAL', bold: true),
          _tableCell('${bill.batches.length} Model(s)', bold: true),
          _tableCell(''),
          _tableCell('${bill.totalUnits} Units', align: pw.Alignment.centerRight, bold: true),
        ],
      ),
    ];

    return pw.Column(
      crossAxisAlignment: pw.CrossAxisAlignment.start,
      children: [
        pw.Text(
          '1. Description of Goods Dispatched',
          style: pw.TextStyle(
            fontSize: 9,
            fontWeight: pw.FontWeight.bold,
            color: PdfColors.black,
          ),
        ),
        pw.SizedBox(height: 2 * PdfPageFormat.mm),
        pw.Table(
          border: border,
          columnWidths: const {
            0: pw.FlexColumnWidth(14),
            1: pw.FlexColumnWidth(32),
            2: pw.FlexColumnWidth(42),
            3: pw.FlexColumnWidth(68),
            4: pw.FlexColumnWidth(30),
          },
          children: rows,
        ),
      ],
    );
  }

  List<pw.Widget> _pdfSerialsWidgets(BillDetail bill) {
    const headerBg = PdfColor.fromInt(0xFFF2F2F2);
    const black = PdfColors.black;

    final widgets = <pw.Widget>[
      pw.Text(
        '2. Serial Number Register',
        style: pw.TextStyle(
          fontSize: 9,
          fontWeight: pw.FontWeight.bold,
          color: black,
        ),
      ),
      pw.SizedBox(height: 2 * PdfPageFormat.mm),
      pw.Table(
        border: const pw.TableBorder(
          top: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
          bottom: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
          left: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
          right: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
          verticalInside: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
        ),
        columnWidths: const {
          0: pw.FlexColumnWidth(156),
          1: pw.FlexColumnWidth(30),
        },
        children: [
          pw.TableRow(
            decoration: const pw.BoxDecoration(color: headerBg),
            children: [
              pw.Padding(
                padding: const pw.EdgeInsets.symmetric(horizontal: 6, vertical: 3.5),
                child: pw.Text(
                  'Model Details & Serial Number Register',
                  style: pw.TextStyle(fontSize: 8, fontWeight: pw.FontWeight.bold, color: black),
                ),
              ),
              pw.Padding(
                padding: const pw.EdgeInsets.symmetric(horizontal: 6, vertical: 3.5),
                child: pw.Align(
                  alignment: pw.Alignment.centerRight,
                  child: pw.Text(
                    'Quantity',
                    style: pw.TextStyle(fontSize: 8, fontWeight: pw.FontWeight.bold, color: black),
                  ),
                ),
              ),
            ],
          ),
        ],
      ),
    ];

    for (int i = 0; i < bill.batches.length; i++) {
      final b = bill.batches[i];
      final descText = (b.productName.isNotEmpty && b.productName != '${b.brand} ${b.model}')
          ? '  |  ${b.productName}'
          : '';

      final serialStrings = <String>[];
      for (int j = 0; j < b.lines.length; j++) {
        final l = b.lines[j];
        final uType = (l.unitType != null && l.unitType!.trim().isNotEmpty)
            ? ' [${l.unitType!.toUpperCase()}]'
            : '';
        serialStrings.add('${j + 1}.\u00A0${l.serialText}$uType');
      }

      int maxLen = 0;
      for (final s in serialStrings) {
        if (s.length > maxLen) maxLen = s.length;
      }
      final itemsPerLine = maxLen > 28 ? 2 : 3;
      final colWidth = itemsPerLine == 2 ? 52 : 34;

      final lines = <String>[];
      for (int k = 0; k < serialStrings.length; k += itemsPerLine) {
        final end = (k + itemsPerLine < serialStrings.length) ? k + itemsPerLine : serialStrings.length;
        final rowItems = serialStrings.sublist(k, end);
        if (rowItems.length == 1) {
          lines.add(rowItems[0]);
        } else {
          final buffer = StringBuffer();
          for (int c = 0; c < rowItems.length; c++) {
            if (c == rowItems.length - 1) {
              buffer.write(rowItems[c]);
            } else {
              buffer.write(rowItems[c].padRight(colWidth, ' '));
            }
          }
          lines.add(buffer.toString());
        }
      }

      // 1. Model title row
      widgets.add(
        pw.Table(
          border: const pw.TableBorder(
            top: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
            bottom: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
            left: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
            right: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
            verticalInside: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
          ),
          columnWidths: const {
            0: pw.FlexColumnWidth(156),
            1: pw.FlexColumnWidth(30),
          },
          children: [
            pw.TableRow(
              decoration: const pw.BoxDecoration(color: headerBg),
              children: [
                pw.Padding(
                  padding: const pw.EdgeInsets.symmetric(horizontal: 6, vertical: 3.5),
                  child: pw.Text(
                    '${i + 1}.  ${b.brand} - ${b.model}$descText',
                    style: pw.TextStyle(
                      fontSize: 8.5,
                      fontWeight: pw.FontWeight.bold,
                      color: black,
                    ),
                  ),
                ),
                pw.Padding(
                  padding: const pw.EdgeInsets.symmetric(horizontal: 6, vertical: 3.5),
                  child: pw.Align(
                    alignment: pw.Alignment.centerRight,
                    child: pw.Text(
                      '${b.quantity} ${b.quantity == 1 ? "Unit" : "Units"}',
                      style: pw.TextStyle(
                        fontSize: 8.5,
                        fontWeight: pw.FontWeight.bold,
                        color: black,
                      ),
                    ),
                  ),
                ),
              ],
            ),
          ],
        ),
      );

      // 2. Page-splittable Table for serial numbers (splits across pages effortlessly row-by-row!)
      if (lines.isNotEmpty) {
        final serialTableRows = <pw.TableRow>[];
        for (final line in lines) {
          serialTableRows.add(
            pw.TableRow(
              children: [
                pw.Padding(
                  padding: const pw.EdgeInsets.symmetric(horizontal: 8, vertical: 1.5),
                  child: pw.Text(
                    line,
                    style: pw.TextStyle(
                      font: pw.Font.courier(),
                      fontSize: 7.5,
                      color: black,
                    ),
                  ),
                ),
              ],
            ),
          );
        }
        widgets.add(
          pw.Table(
            border: const pw.TableBorder(
              left: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
              right: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
              bottom: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
            ),
            columnWidths: const {
              0: pw.FlexColumnWidth(1),
            },
            children: serialTableRows,
          ),
        );
      } else {
        widgets.add(
          pw.Container(
            width: double.infinity,
            decoration: const pw.BoxDecoration(
              color: PdfColors.white,
              border: pw.Border(
                left: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
                right: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
                bottom: pw.BorderSide(color: black, width: 0.25 * PdfPageFormat.mm),
              ),
            ),
            padding: const pw.EdgeInsets.fromLTRB(8, 4, 8, 5),
            child: pw.Text(
              '   No scanned serial numbers recorded for this batch',
              style: const pw.TextStyle(
                fontSize: 7.5,
                color: PdfColor.fromInt(0xFF505050),
                fontStyle: pw.FontStyle.italic,
              ),
            ),
          ),
        );
      }

      widgets.add(pw.SizedBox(height: 2 * PdfPageFormat.mm));
    }

    return widgets;
  }

  pw.Widget _pdfSignatureBlock() {
    const black = PdfColors.black;
    return pw.Table(
      border: pw.TableBorder.all(color: black, width: 0.25 * PdfPageFormat.mm),
      columnWidths: const {
        0: pw.FlexColumnWidth(105),
        1: pw.FlexColumnWidth(81),
      },
      children: [
        pw.TableRow(
          children: [
            // Left Box: Declaration & Receiver
            pw.Container(
              height: 75,
              padding: const pw.EdgeInsets.fromLTRB(7, 5, 7, 5),
              child: pw.Column(
                crossAxisAlignment: pw.CrossAxisAlignment.start,
                mainAxisAlignment: pw.MainAxisAlignment.spaceBetween,
                children: [
                  pw.Column(
                    crossAxisAlignment: pw.CrossAxisAlignment.start,
                    children: [
                      pw.Text(
                        'Declaration:',
                        style: pw.TextStyle(fontSize: 7.5, fontWeight: pw.FontWeight.bold, color: black),
                      ),
                      pw.SizedBox(height: 2),
                      pw.Text(
                        'We declare that this Delivery Challan shows the actual quantity of goods\ndispatched and all serial numbers listed have been physically scanned\nand verified prior to warehouse release.',
                        style: const pw.TextStyle(fontSize: 6.8, color: black),
                      ),
                    ],
                  ),
                  pw.Text(
                    "Customer / Receiver's Signature & Seal",
                    style: pw.TextStyle(fontSize: 7.5, fontWeight: pw.FontWeight.bold, color: black),
                  ),
                ],
              ),
            ),
            // Right Box: Authorized Signatory
            pw.Container(
              height: 75,
              padding: const pw.EdgeInsets.fromLTRB(7, 5, 7, 5),
              child: pw.Column(
                crossAxisAlignment: pw.CrossAxisAlignment.start,
                mainAxisAlignment: pw.MainAxisAlignment.spaceBetween,
                children: [
                  pw.Column(
                    crossAxisAlignment: pw.CrossAxisAlignment.start,
                    children: [
                      pw.Text(
                        'for GLOBAL LOGISTICS',
                        style: pw.TextStyle(fontSize: 8, fontWeight: pw.FontWeight.bold, color: black),
                      ),
                      pw.SizedBox(height: 1),
                      pw.Text(
                        '(Central Warehouse Dispatch Authority)',
                        style: const pw.TextStyle(fontSize: 6.8, color: black),
                      ),
                    ],
                  ),
                  pw.Align(
                    alignment: pw.Alignment.bottomRight,
                    child: pw.Text(
                      'Authorised Signatory',
                      style: pw.TextStyle(fontSize: 7.5, fontWeight: pw.FontWeight.bold, color: black),
                    ),
                  ),
                ],
              ),
            ),
          ],
        ),
      ],
    );
  }

  pw.Widget _pdfFooter(pw.Context ctx, BillDetail bill) {
    return pw.Container(
      alignment: pw.Alignment.center,
      margin: const pw.EdgeInsets.only(top: 6),
      child: pw.Text(
        'This is a Computer Generated Delivery Challan | Bill #${bill.billNumber} | Page ${ctx.pageNumber} of ${ctx.pagesCount}',
        style: const pw.TextStyle(fontSize: 7, color: PdfColor.fromInt(0xFF3C3C3C)),
      ),
    );
  }

  // ── UI ──────────────────────────────────────────────────────────────────────

  bool _isGeneratingPdf = false;

  Future<void> _openPdfPreview() async {
    if (_detail == null || _isGeneratingPdf) return;
    setState(() => _isGeneratingPdf = true);
    try {
      final doc = await _buildPdf(_detail!);
      final bytes = await doc.save();
      if (!mounted) return;
      await Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => BillPdfViewerScreen(
            bill: _detail!,
            prebuiltPdfBytes: bytes,
            onBuildPdf: _buildPdf,
          ),
        ),
      );
    } catch (e) {
      if (mounted) {
        TopToast.show(
          context,
          message: 'Preview error: $e',
          backgroundColor: const Color(0xFFE11D48),
          icon: Icons.error_outline_rounded,
        );
      }
    } finally {
      if (mounted) setState(() => _isGeneratingPdf = false);
    }
  }

  Future<void> _sharePdf() async {
    if (_detail == null || _isGeneratingPdf) return;
    setState(() => _isGeneratingPdf = true);
    try {
      final doc = await _buildPdf(_detail!);
      final bytes = await doc.save();
      await Printing.sharePdf(
        bytes: bytes,
        filename: 'Bill_${_detail!.billNumber}.pdf',
      );
    } catch (e) {
      if (mounted) {
        TopToast.show(
          context,
          message: 'Share error: $e',
          backgroundColor: const Color(0xFFE11D48),
          icon: Icons.error_outline_rounded,
        );
      }
    } finally {
      if (mounted) setState(() => _isGeneratingPdf = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFFF8FAFC),
      appBar: AppBar(
        toolbarHeight: context.isTablet ? 68 : 56,
        backgroundColor: Colors.white,
        elevation: 0,
        title: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Flexible(
              child: Text(
                'Bill: ${widget.billNumber}',
                style: TextStyle(
                  color: const Color(0xFF0F172A),
                  fontSize: context.isTablet ? 18 : 15,
                  fontWeight: FontWeight.bold,
                ),
                overflow: TextOverflow.ellipsis,
              ),
            ),
            if (_detail?.isCancelled == true) ...[
              const SizedBox(width: 8),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 2),
                decoration: BoxDecoration(
                  color: const Color(0xFFFEE2E2),
                  borderRadius: BorderRadius.circular(4),
                  border: Border.all(color: const Color(0xFFFCA5A5)),
                ),
                child: const Text(
                  'CANCELLED',
                  style: TextStyle(
                    fontSize: 10,
                    fontWeight: FontWeight.bold,
                    color: Color(0xFFDC2626),
                    letterSpacing: 0.3,
                  ),
                ),
              ),
            ],
          ],
        ),
        iconTheme: const IconThemeData(color: Color(0xFF0F172A)),
        actions: [
          if (_detail != null) ...[
            IconButton(
              iconSize: context.isTablet ? 26 : 22,
              icon: const Icon(Icons.share_outlined, color: Color(0xFF3C3489)),
              tooltip: 'Share PDF',
              onPressed: _isGeneratingPdf ? null : _sharePdf,
            ),
            IconButton(
              iconSize: context.isTablet ? 26 : 22,
              icon: _isPrintingToOfficePc
                  ? const SizedBox(
                      width: 20,
                      height: 20,
                      child: CircularProgressIndicator(strokeWidth: 2, color: Color(0xFF3C3489)),
                    )
                  : _printCooldownSeconds > 0
                      ? Container(
                          padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 2),
                          decoration: BoxDecoration(
                            color: const Color(0xFFE2E8F0),
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: Text(
                            '${_printCooldownSeconds}s',
                            style: const TextStyle(fontSize: 11, fontWeight: FontWeight.bold, color: Color(0xFF64748B)),
                          ),
                        )
                      : const Icon(Icons.print_rounded, color: Color(0xFF3C3489)),
              tooltip: _printCooldownSeconds > 0
                  ? 'Wait ${_printCooldownSeconds}s'
                  : 'Print to Office PC',
              onPressed: (_isPrintingToOfficePc || _printCooldownSeconds > 0) ? null : _printToOfficePc,
            ),
            if (context.isTablet) const SizedBox(width: 8),
          ],
        ],
      ),
      body: _loading
          ? const Center(child: CircularProgressIndicator(color: Color(0xFF3C3489)))
          : _error != null
              ? Center(
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      const Icon(Icons.error_outline, color: Color(0xFFE11D48), size: 48),
                      const SizedBox(height: 12),
                      Text(_error!, textAlign: TextAlign.center, style: const TextStyle(color: Color(0xFF64748B))),
                      const SizedBox(height: 12),
                      ElevatedButton.icon(
                        onPressed: _load,
                        icon: const Icon(Icons.refresh, size: 16),
                        label: const Text('Retry'),
                        style: ElevatedButton.styleFrom(backgroundColor: const Color(0xFF3C3489), foregroundColor: Colors.white),
                      ),
                    ],
                  ),
                )
              : _buildDetail(_detail!),
      bottomNavigationBar: _detail != null
          ? SafeArea(
              child: Container(
                padding: EdgeInsets.fromLTRB(
                  context.isTablet ? 24 : 16,
                  12,
                  context.isTablet ? 24 : 16,
                  context.isTablet ? 18 : 14,
                ),
                decoration: const BoxDecoration(
                  color: Colors.white,
                  border: Border(top: BorderSide(color: Color(0xFFE2E8F0))),
                ),
                child: Row(
                  children: [
                    Expanded(
                      flex: 1,
                      child: SizedBox(
                        height: context.isTablet ? 58 : 48,
                        child: OutlinedButton.icon(
                          onPressed: _isGeneratingPdf ? null : _openPdfPreview,
                          icon: Icon(Icons.picture_as_pdf_outlined, size: context.isTablet ? 22 : 18),
                          label: Text(
                            'View / Share',
                            style: TextStyle(
                              fontWeight: FontWeight.bold,
                              fontSize: context.isTablet ? 15 : 13,
                            ),
                          ),
                          style: OutlinedButton.styleFrom(
                            foregroundColor: const Color(0xFF3C3489),
                            side: const BorderSide(color: Color(0xFF3C3489)),
                            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(context.isTablet ? 14 : 12)),
                          ),
                        ),
                      ),
                    ),
                    SizedBox(width: context.isTablet ? 16 : 12),
                    Expanded(
                      flex: 2,
                      child: SizedBox(
                        height: context.isTablet ? 58 : 48,
                        child: ElevatedButton.icon(
                          onPressed: (_isPrintingToOfficePc || _printCooldownSeconds > 0)
                              ? null
                              : _printToOfficePc,
                          icon: _isPrintingToOfficePc
                              ? const SizedBox(
                                  width: 18,
                                  height: 18,
                                  child: CircularProgressIndicator(color: Colors.white, strokeWidth: 2),
                                )
                              : Icon(
                                  _printCooldownSeconds > 0
                                      ? Icons.hourglass_top_rounded
                                      : Icons.print_rounded,
                                  size: context.isTablet ? 22 : 20,
                                ),
                          label: Text(
                            _isPrintingToOfficePc
                                ? 'Printing on Office PC...'
                                : _printCooldownSeconds > 0
                                    ? 'Print on Office PC (${_printCooldownSeconds}s)'
                                    : (_detail!.isCancelled ? 'Print Cancelled Challan' : 'Print on Office PC'),
                            style: TextStyle(
                              fontWeight: FontWeight.bold,
                              fontSize: context.isTablet ? 16 : 14,
                            ),
                          ),
                          style: ElevatedButton.styleFrom(
                            backgroundColor: _printCooldownSeconds > 0
                                ? const Color(0xFF94A3B8)
                                : (_detail!.isCancelled ? const Color(0xFFDC2626) : const Color(0xFF059669)),
                            foregroundColor: Colors.white,
                            disabledBackgroundColor: _printCooldownSeconds > 0
                                ? const Color(0xFF94A3B8)
                                : null,
                            disabledForegroundColor: Colors.white,
                            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(context.isTablet ? 14 : 12)),
                            elevation: _printCooldownSeconds > 0 ? 0 : 1.5,
                          ),
                        ),
                      ),
                    ),
                  ],
                ),
              ),
            )
          : null,
    );
  }

  Widget _buildOfficePrinterBar() {
    final hasPrinters = _officePrinters.isNotEmpty;
    return Container(
      margin: EdgeInsets.only(bottom: context.isTablet ? 16 : 12),
      padding: EdgeInsets.symmetric(
        horizontal: context.isTablet ? 16 : 12,
        vertical: context.isTablet ? 10 : 8,
      ),
      decoration: BoxDecoration(
        color: const Color(0xFFEEF2FF),
        borderRadius: BorderRadius.circular(context.isTablet ? 14 : 10),
        border: Border.all(color: const Color(0xFFC7D2FE)),
      ),
      child: Row(
        children: [
          Container(
            padding: const EdgeInsets.all(6),
            decoration: BoxDecoration(
              color: const Color(0xFF3C3489),
              borderRadius: BorderRadius.circular(6),
            ),
            child: const Icon(Icons.print_rounded, size: 16, color: Colors.white),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text(
                  'Office PC Print Server (Tailscale)',
                  style: TextStyle(fontSize: 11, fontWeight: FontWeight.bold, color: Color(0xFF3C3489)),
                ),
                Text(
                  hasPrinters
                      ? 'Target: ${_selectedOfficePrinter ?? "Default Printer"}'
                      : 'Connecting to Office PC...',
                  style: const TextStyle(fontSize: 12, color: Color(0xFF334155), fontWeight: FontWeight.w500),
                  overflow: TextOverflow.ellipsis,
                ),
              ],
            ),
          ),
          if (hasPrinters && _officePrinters.length > 1)
            PopupMenuButton<String>(
              icon: const Icon(Icons.arrow_drop_down_circle_outlined, color: Color(0xFF3C3489), size: 20),
              tooltip: 'Switch Office PC Printer',
              onSelected: (val) => setState(() => _selectedOfficePrinter = val),
              itemBuilder: (ctx) => _officePrinters.map((p) {
                final name = p['name'] as String;
                final isDef = p['is_default'] == true;
                return PopupMenuItem<String>(
                  value: name,
                  child: Row(
                    children: [
                      Icon(
                        _selectedOfficePrinter == name ? Icons.check_circle : Icons.circle_outlined,
                        size: 16,
                        color: _selectedOfficePrinter == name ? const Color(0xFF059669) : Colors.grey,
                      ),
                      const SizedBox(width: 8),
                      Expanded(child: Text(name, style: const TextStyle(fontSize: 12))),
                      if (isDef)
                        Container(
                          margin: const EdgeInsets.only(left: 6),
                          padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
                          decoration: BoxDecoration(
                            color: const Color(0xFFDCFCE7),
                            borderRadius: BorderRadius.circular(4),
                          ),
                          child: const Text('Default', style: TextStyle(fontSize: 9, color: Color(0xFF166534))),
                        ),
                    ],
                  ),
                );
              }).toList(),
            ),
        ],
      ),
    );
  }

  Widget _buildCancellationBanner(BillDetail bill) {
    return Container(
      margin: EdgeInsets.only(bottom: context.isTablet ? 16 : 12),
      padding: EdgeInsets.all(context.isTablet ? 16 : 12),
      decoration: BoxDecoration(
        color: const Color(0xFFFEF2F2),
        borderRadius: BorderRadius.circular(context.isTablet ? 14 : 10),
        border: Border.all(color: const Color(0xFFFCA5A5), width: 1.5),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Container(
                padding: const EdgeInsets.all(6),
                decoration: BoxDecoration(
                  color: const Color(0xFFDC2626),
                  borderRadius: BorderRadius.circular(6),
                ),
                child: const Icon(Icons.block_rounded, size: 18, color: Colors.white),
              ),
              const SizedBox(width: 10),
              const Expanded(
                child: Text(
                  'THIS BILL HAS BEEN CANCELLED',
                  style: TextStyle(
                    fontSize: 13,
                    fontWeight: FontWeight.bold,
                    color: Color(0xFF991B1B),
                    letterSpacing: 0.3,
                  ),
                ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          const Text(
            'All matched serial numbers from this outward dispatch have been returned to warehouse inventory.',
            style: TextStyle(fontSize: 12, color: Color(0xFF7F1D1D), height: 1.3),
          ),
          if ((bill.cancelledByName != null && bill.cancelledByName!.isNotEmpty) ||
              (bill.cancelledAt != null && bill.cancelledAt!.isNotEmpty) ||
              (bill.cancelReason != null && bill.cancelReason!.isNotEmpty)) ...[
            const SizedBox(height: 8),
            Container(
              padding: const EdgeInsets.all(8),
              decoration: BoxDecoration(
                color: Colors.white.withValues(alpha: 0.7),
                borderRadius: BorderRadius.circular(6),
                border: Border.all(color: const Color(0xFFFECACA)),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  if (bill.cancelledByName != null && bill.cancelledByName!.isNotEmpty)
                    _cancelMetaRow('Cancelled By:', bill.cancelledByName!),
                  if (bill.cancelledAt != null && bill.cancelledAt!.isNotEmpty)
                    _cancelMetaRow('Cancelled At:', bill.cancelledAt!),
                  if (bill.cancelReason != null && bill.cancelReason!.isNotEmpty)
                    _cancelMetaRow('Reason:', bill.cancelReason!),
                ],
              ),
            ),
          ],
        ],
      ),
    );
  }

  Widget _cancelMetaRow(String label, String value) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 1.5),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 90,
            child: Text(
              label,
              style: const TextStyle(
                fontSize: 11,
                fontWeight: FontWeight.w600,
                color: Color(0xFF991B1B),
              ),
            ),
          ),
          Expanded(
            child: Text(
              value,
              style: const TextStyle(
                fontSize: 11,
                color: Color(0xFF450A0A),
                fontWeight: FontWeight.w500,
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildDetail(BillDetail bill) {
    return SingleChildScrollView(
      padding: EdgeInsets.all(context.isTablet ? 26 : 16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // ── Cancellation warning banner
          if (bill.isCancelled) _buildCancellationBanner(bill),

          // ── Office PC printer status
          _buildOfficePrinterBar(),

          // ── Bill info card
          _infoCard(bill),
          SizedBox(height: context.isTablet ? 22 : 16),

          // ── Models summary
          _sectionHeader('Models & Quantities', Icons.inventory_2_outlined),
          SizedBox(height: context.isTablet ? 12 : 8),
          ...bill.batches.asMap().entries.map((e) => _batchCard(e.key + 1, e.value)),

          SizedBox(height: context.isTablet ? 22 : 16),
          // ── Serial register
          _sectionHeader(
            'Scanned Serial Numbers',
            Icons.qr_code_scanner,
            trailing: _buildSerialsHeaderTrailing(bill),
          ),
          SizedBox(height: context.isTablet ? 12 : 8),
          _serialsTable(bill),

          const SizedBox(height: 80), // space for bottom bar
        ],
      ),
    );
  }

  Widget _infoCard(BillDetail bill) {
    return Container(
      padding: EdgeInsets.all(context.isTablet ? 20 : 14),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(context.isTablet ? 18 : 14),
        border: Border.all(color: bill.isCancelled ? const Color(0xFFFECACA) : const Color(0xFFE2E8F0)),
        boxShadow: context.isTablet
            ? [
                BoxShadow(
                  color: Colors.black.withValues(alpha: 0.02),
                  blurRadius: 8,
                  offset: const Offset(0, 3),
                ),
              ]
            : null,
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(children: [
            Container(
              padding: EdgeInsets.symmetric(
                horizontal: context.isTablet ? 12 : 8,
                vertical: context.isTablet ? 5 : 3,
              ),
              decoration: BoxDecoration(
                color: bill.isCancelled ? const Color(0xFF991B1B) : const Color(0xFF1E1B4B),
                borderRadius: BorderRadius.circular(context.isTablet ? 8 : 6),
              ),
              child: Text(
                bill.billNumber,
                style: TextStyle(
                  color: Colors.white,
                  fontSize: context.isTablet ? 15 : 12,
                  fontWeight: FontWeight.bold,
                ),
              ),
            ),
            if (bill.isCancelled) ...[
              const SizedBox(width: 8),
              Container(
                padding: EdgeInsets.symmetric(
                  horizontal: context.isTablet ? 10 : 7,
                  vertical: context.isTablet ? 5 : 3,
                ),
                decoration: BoxDecoration(
                  color: const Color(0xFFFEE2E2),
                  borderRadius: BorderRadius.circular(context.isTablet ? 8 : 6),
                  border: Border.all(color: const Color(0xFFFCA5A5)),
                ),
                child: Text(
                  'CANCELLED',
                  style: TextStyle(
                    color: const Color(0xFFDC2626),
                    fontSize: context.isTablet ? 12 : 10,
                    fontWeight: FontWeight.bold,
                  ),
                ),
              ),
            ],
            const Spacer(),
            Container(
              padding: EdgeInsets.symmetric(
                horizontal: context.isTablet ? 10 : 7,
                vertical: context.isTablet ? 5 : 3,
              ),
              decoration: BoxDecoration(
                color: const Color(0xFFECFDF5),
                borderRadius: BorderRadius.circular(context.isTablet ? 8 : 6),
              ),
              child: Text(
                '${bill.totalUnits} units',
                style: TextStyle(
                  color: const Color(0xFF059669),
                  fontSize: context.isTablet ? 13 : 11,
                  fontWeight: FontWeight.w600,
                ),
              ),
            ),
          ]),
          SizedBox(height: context.isTablet ? 14 : 10),
          if (bill.isCancelled) ...[
            _infoRow(Icons.block_rounded, 'Status', 'CANCELLED'),
            if (bill.cancelledByName != null && bill.cancelledByName!.isNotEmpty)
              _infoRow(Icons.person_off_outlined, 'Cancelled By', bill.cancelledByName!),
            if (bill.cancelledAt != null && bill.cancelledAt!.isNotEmpty)
              _infoRow(Icons.access_time_outlined, 'Cancelled At', bill.cancelledAt!),
            if (bill.cancelReason != null && bill.cancelReason!.isNotEmpty)
              _infoRow(Icons.comment_outlined, 'Cancel Reason', bill.cancelReason!),
          ],
          _infoRow(Icons.store_outlined, 'Shop', bill.shopCity.trim().isNotEmpty ? '${bill.shopName} – ${bill.shopCity.trim()}' : bill.shopName),
          if (bill.shopGstin != null && bill.shopGstin!.trim().isNotEmpty)
            _infoRow(Icons.badge_outlined, 'GSTIN / UIN', bill.shopGstin!.trim()),
          if (bill.shopAddress != null && bill.shopAddress!.trim().isNotEmpty)
            _infoRow(Icons.location_on_outlined, 'Address', bill.shopAddress!.trim()),
          if ((bill.shopState != null && bill.shopState!.trim().isNotEmpty) || (bill.shopPincode != null && bill.shopPincode!.trim().isNotEmpty))
            _infoRow(
              Icons.map_outlined,
              'State / PIN',
              [
                if (bill.shopState != null && bill.shopState!.trim().isNotEmpty) bill.shopState!.trim(),
                if (bill.shopPincode != null && bill.shopPincode!.trim().isNotEmpty) bill.shopPincode!.trim(),
              ].join(' - '),
            ),
          if (bill.shopPhone != null && bill.shopPhone!.trim().isNotEmpty)
            _infoRow(Icons.phone_outlined, 'Phone', bill.shopPhone!.trim()),
          if (bill.shopContactPerson != null && bill.shopContactPerson!.trim().isNotEmpty)
            _infoRow(Icons.person_pin_outlined, 'Contact Person', bill.shopContactPerson!.trim()),
          _infoRow(Icons.calendar_today_outlined, 'Date', bill.transactionDate),
          _infoRow(Icons.person_outline, 'Dispatched By', bill.dispatchedByName),
          if ((bill.vehicleNumber != null && bill.vehicleNumber!.trim().isNotEmpty) ||
              (bill.deliveryReference != null &&
                  !bill.deliveryReference!.toLowerCase().startsWith('tally:') &&
                  bill.deliveryReference!.trim().toLowerCase() != bill.billNumber.trim().toLowerCase()))
            _infoRow(
              Icons.local_shipping_outlined,
              'Vehicle / Ref',
              (bill.vehicleNumber != null && bill.vehicleNumber!.trim().isNotEmpty)
                  ? bill.vehicleNumber!.trim()
                  : bill.deliveryReference!,
            ),
          if (bill.transporterName != null && bill.transporterName!.trim().isNotEmpty)
            _infoRow(Icons.local_shipping, 'Transporter', bill.transporterName!.trim()),
          if (bill.deliveryNote != null && bill.deliveryNote!.trim().isNotEmpty)
            _infoRow(Icons.description_outlined, 'Delivery Note / LR', bill.deliveryNote!.trim()),
          if (bill.destination != null && bill.destination!.trim().isNotEmpty)
            _infoRow(Icons.place_outlined, 'Destination', bill.destination!.trim()),
          if (bill.remarks != null)
            _infoRow(Icons.notes_outlined, 'Remarks', bill.remarks!),
        ],
      ),
    );
  }

  Widget _infoRow(IconData icon, String label, String value) {
    return Padding(
      padding: EdgeInsets.only(bottom: context.isTablet ? 8 : 5),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(icon, size: context.isTablet ? 18 : 15, color: const Color(0xFF94A3B8)),
          SizedBox(width: context.isTablet ? 8 : 6),
          Text(
            '$label: ',
            style: TextStyle(
              fontSize: context.isTablet ? 14 : 12,
              color: const Color(0xFF94A3B8),
            ),
          ),
          Expanded(
            child: Text(
              value,
              style: TextStyle(
                fontSize: context.isTablet ? 14 : 12,
                fontWeight: FontWeight.w600,
                color: const Color(0xFF0F172A),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _sectionHeader(String title, IconData icon, {Widget? trailing}) {
    return Row(
      children: [
        Icon(icon, size: context.isTablet ? 20 : 16, color: const Color(0xFF3C3489)),
        SizedBox(width: context.isTablet ? 8 : 6),
        Text(
          title,
          style: TextStyle(
            fontSize: context.isTablet ? 16 : 13,
            fontWeight: FontWeight.bold,
            color: const Color(0xFF0F172A),
          ),
        ),
        if (trailing != null) ...[
          const Spacer(),
          trailing,
        ],
      ],
    );
  }

  Widget _batchCard(int no, BillBatch batch) {
    return Container(
      margin: EdgeInsets.only(bottom: context.isTablet ? 10 : 8),
      padding: EdgeInsets.all(context.isTablet ? 16 : 12),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(context.isTablet ? 14 : 10),
        border: Border.all(color: batch.isCancelled ? const Color(0xFFFECACA) : const Color(0xFFE2E8F0)),
      ),
      child: Row(
        children: [
          Container(
            width: context.isTablet ? 42 : 32,
            height: context.isTablet ? 42 : 32,
            alignment: Alignment.center,
            decoration: BoxDecoration(
              color: batch.isCancelled ? const Color(0xFFFEE2E2) : const Color(0xFFEEF2FF),
              borderRadius: BorderRadius.circular(context.isTablet ? 10 : 8),
            ),
            child: Text(
              '$no',
              style: TextStyle(
                color: batch.isCancelled ? const Color(0xFFDC2626) : const Color(0xFF3C3489),
                fontWeight: FontWeight.bold,
                fontSize: context.isTablet ? 16 : 13,
              ),
            ),
          ),
          SizedBox(width: context.isTablet ? 14 : 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Flexible(
                      child: Text(
                        '${batch.brand} ${batch.model}',
                        style: TextStyle(
                          fontSize: context.isTablet ? 15 : 13,
                          fontWeight: FontWeight.bold,
                          color: batch.isCancelled ? const Color(0xFF991B1B) : const Color(0xFF0F172A),
                        ),
                        overflow: TextOverflow.ellipsis,
                      ),
                    ),
                    if (batch.isCancelled) ...[
                      const SizedBox(width: 6),
                      Container(
                        padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
                        decoration: BoxDecoration(
                          color: const Color(0xFFFEE2E2),
                          borderRadius: BorderRadius.circular(4),
                          border: Border.all(color: const Color(0xFFFCA5A5)),
                        ),
                        child: const Text(
                          'CANCELLED',
                          style: TextStyle(
                            fontSize: 9,
                            fontWeight: FontWeight.bold,
                            color: Color(0xFFDC2626),
                          ),
                        ),
                      ),
                    ],
                  ],
                ),
                Text(
                  batch.productName,
                  style: TextStyle(
                    fontSize: context.isTablet ? 13 : 11,
                    color: const Color(0xFF64748B),
                  ),
                ),
              ],
            ),
          ),
          Container(
            padding: EdgeInsets.symmetric(
              horizontal: context.isTablet ? 12 : 8,
              vertical: context.isTablet ? 5 : 3,
            ),
            decoration: BoxDecoration(
              color: batch.isCancelled ? const Color(0xFFFEE2E2) : const Color(0xFFECFDF5),
              borderRadius: BorderRadius.circular(6),
            ),
            child: Text(
              '${batch.quantity} u',
              style: TextStyle(
                color: batch.isCancelled ? const Color(0xFFDC2626) : const Color(0xFF059669),
                fontWeight: FontWeight.bold,
                fontSize: context.isTablet ? 14 : 12,
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildSerialsHeaderTrailing(BillDetail bill) {
    final allBrands = bill.batches
        .map((b) => b.brand.trim().isNotEmpty
            ? b.brand.trim().toUpperCase()
            : (b.model.split(' ').firstOrNull?.toUpperCase() ?? 'OTHER'))
        .toSet();
    final allCollapsed = allBrands.isNotEmpty && _collapsedBrands.containsAll(allBrands);

    return InkWell(
      onTap: () {
        setState(() {
          if (allCollapsed) {
            _collapsedBrands.clear();
          } else {
            _collapsedBrands.addAll(allBrands);
          }
        });
      },
      borderRadius: BorderRadius.circular(6),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              allCollapsed ? Icons.unfold_more_rounded : Icons.unfold_less_rounded,
              size: context.isTablet ? 16 : 14,
              color: const Color(0xFF4F46E5),
            ),
            const SizedBox(width: 4),
            Text(
              allCollapsed ? 'Expand All' : 'Collapse All',
              style: TextStyle(
                fontSize: context.isTablet ? 13 : 11,
                fontWeight: FontWeight.w600,
                color: const Color(0xFF4F46E5),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _serialsTable(BillDetail bill) {
    if (bill.batches.isEmpty) {
      return Container(
        padding: const EdgeInsets.all(20),
        alignment: Alignment.center,
        decoration: BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.circular(10),
          border: Border.all(color: const Color(0xFFE2E8F0)),
        ),
        child: const Text('No models or serial lines available', style: TextStyle(color: Color(0xFF94A3B8))),
      );
    }

    // 1. Group batches by Brand
    final Map<String, List<BillBatch>> brandGroups = {};
    for (final b in bill.batches) {
      final brand = b.brand.trim().isNotEmpty
          ? b.brand.trim().toUpperCase()
          : (b.model.split(' ').firstOrNull?.toUpperCase() ?? 'OTHER');
      brandGroups.putIfAbsent(brand, () => []).add(b);
    }

    final query = _serialSearchQuery.trim().toUpperCase();

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        // Quick Serial Filter / Search
        Container(
          margin: const EdgeInsets.only(bottom: 12),
          decoration: BoxDecoration(
            color: Colors.white,
            borderRadius: BorderRadius.circular(context.isTablet ? 12 : 10),
            border: Border.all(color: const Color(0xFFE2E8F0)),
          ),
          child: TextField(
            textCapitalization: TextCapitalization.characters,
            inputFormatters: const [UpperCaseTextFormatter()],
            onChanged: (val) => setState(() => _serialSearchQuery = val),
            style: TextStyle(fontSize: context.isTablet ? 14 : 12),
            decoration: InputDecoration(
              hintText: 'Search serial number across brands...',
              hintStyle: TextStyle(
                color: const Color(0xFF94A3B8),
                fontSize: context.isTablet ? 14 : 12,
              ),
              prefixIcon: Icon(
                Icons.search_rounded,
                size: context.isTablet ? 20 : 18,
                color: const Color(0xFF64748B),
              ),
              suffixIcon: _serialSearchQuery.isNotEmpty
                  ? IconButton(
                      icon: const Icon(Icons.close_rounded, size: 18),
                      onPressed: () => setState(() => _serialSearchQuery = ''),
                    )
                  : null,
              contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
              border: InputBorder.none,
              isDense: true,
            ),
          ),
        ),

        // Brand sections
        ...brandGroups.entries.map((brandEntry) {
          final brandName = brandEntry.key;
          final batches = brandEntry.value;
          return _buildBrandGroupCard(brandName, batches, query);
        }),
      ],
    );
  }

  Widget _buildBrandGroupCard(String brandName, List<BillBatch> batches, String query) {
    final totalBrandSerials = batches.fold<int>(0, (sum, b) => sum + b.lines.length);
    final totalBrandQty = batches.fold<int>(0, (sum, b) => sum + b.quantity);

    // Filter lines if query is not empty
    final filteredBatches = batches.map((b) {
      if (query.isEmpty) return b;
      final matchedLines = b.lines
          .where((l) => matchesFlexibleSearch(query, [l.serialText]))
          .toList();
      return BillBatch(
        batchId: b.batchId,
        productId: b.productId,
        productName: b.productName,
        brand: b.brand,
        model: b.model,
        quantity: b.quantity,
        matchedCount: b.matchedCount,
        unmatchedCount: b.unmatchedCount,
        flaggedCount: b.flaggedCount,
        isCancelled: b.isCancelled,
        lines: matchedLines,
      );
    }).toList();

    final visibleSerialsCount = filteredBatches.fold<int>(0, (sum, b) => sum + b.lines.length);
    if (query.isNotEmpty && visibleSerialsCount == 0) {
      return const SizedBox.shrink();
    }

    final isCollapsed = _collapsedBrands.contains(brandName);

    return Container(
      margin: EdgeInsets.only(bottom: context.isTablet ? 16 : 12),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(context.isTablet ? 16 : 12),
        border: Border.all(color: const Color(0xFFE2E8F0)),
        boxShadow: context.isTablet
            ? [
                BoxShadow(
                  color: Colors.black.withValues(alpha: 0.02),
                  blurRadius: 8,
                  offset: const Offset(0, 3),
                ),
              ]
            : null,
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          // ── Brand Header
          InkWell(
            onTap: () {
              setState(() {
                if (isCollapsed) {
                  _collapsedBrands.remove(brandName);
                } else {
                  _collapsedBrands.add(brandName);
                }
              });
            },
            borderRadius: BorderRadius.vertical(
              top: Radius.circular(context.isTablet ? 15 : 11),
              bottom: isCollapsed ? Radius.circular(context.isTablet ? 15 : 11) : Radius.zero,
            ),
            child: Container(
              padding: EdgeInsets.symmetric(
                horizontal: context.isTablet ? 16 : 12,
                vertical: context.isTablet ? 14 : 10,
              ),
              decoration: BoxDecoration(
                color: const Color(0xFFF1F5F9),
                borderRadius: BorderRadius.vertical(
                  top: Radius.circular(context.isTablet ? 15 : 11),
                  bottom: isCollapsed ? Radius.circular(context.isTablet ? 15 : 11) : Radius.zero,
                ),
                border: isCollapsed
                    ? null
                    : const Border(bottom: BorderSide(color: Color(0xFFE2E8F0))),
              ),
              child: Row(
                children: [
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                    decoration: BoxDecoration(
                      color: const Color(0xFF3C3489),
                      borderRadius: BorderRadius.circular(6),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        const Icon(Icons.verified_rounded, size: 14, color: Colors.white),
                        const SizedBox(width: 5),
                        Text(
                          brandName,
                          style: TextStyle(
                            color: Colors.white,
                            fontSize: context.isTablet ? 13 : 11.5,
                            fontWeight: FontWeight.bold,
                            letterSpacing: 0.8,
                          ),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(width: 10),
                  Text(
                    '${batches.length} ${batches.length == 1 ? "Model" : "Models"}',
                    style: TextStyle(
                      fontSize: context.isTablet ? 13 : 11,
                      color: const Color(0xFF64748B),
                      fontWeight: FontWeight.w500,
                    ),
                  ),
                  const Spacer(),
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                    decoration: BoxDecoration(
                      color: const Color(0xFFECFDF5),
                      borderRadius: BorderRadius.circular(6),
                      border: Border.all(color: const Color(0xFFA7F3D0)),
                    ),
                    child: Text(
                      '$totalBrandSerials / $totalBrandQty Serials',
                      style: TextStyle(
                        color: const Color(0xFF059669),
                        fontWeight: FontWeight.bold,
                        fontSize: context.isTablet ? 12 : 10.5,
                      ),
                    ),
                  ),
                  const SizedBox(width: 6),
                  Icon(
                    isCollapsed ? Icons.keyboard_arrow_down_rounded : Icons.keyboard_arrow_up_rounded,
                    color: const Color(0xFF94A3B8),
                    size: context.isTablet ? 22 : 18,
                  ),
                ],
              ),
            ),
          ),

          // ── Models & Serials inside Brand
          if (!isCollapsed)
            Padding(
              padding: EdgeInsets.all(context.isTablet ? 14 : 10),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: filteredBatches.asMap().entries.map((batchEntry) {
                  final bIdx = batchEntry.key;
                  final batch = batchEntry.value;
                  return _buildModelSerialSection(bIdx + 1, batch);
                }).toList(),
              ),
            ),
        ],
      ),
    );
  }

  Widget _buildModelSerialSection(int modelNumber, BillBatch batch) {
    return Container(
      margin: const EdgeInsets.only(bottom: 12),
      decoration: BoxDecoration(
        color: const Color(0xFFFAFAFA),
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: const Color(0xFFE2E8F0)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          // Model Subheader
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
            decoration: const BoxDecoration(
              color: Color(0xFFF8FAFC),
              borderRadius: BorderRadius.vertical(top: Radius.circular(9)),
              border: Border(bottom: BorderSide(color: Color(0xFFE2E8F0))),
            ),
            child: Row(
              children: [
                Container(
                  width: 22,
                  height: 22,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    color: const Color(0xFFEEF2FF),
                    borderRadius: BorderRadius.circular(4),
                  ),
                  child: Text(
                    '$modelNumber',
                    style: const TextStyle(
                      fontSize: 11,
                      fontWeight: FontWeight.bold,
                      color: Color(0xFF4F46E5),
                    ),
                  ),
                ),
                const SizedBox(width: 8),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        batch.model,
                        style: TextStyle(
                          fontSize: context.isTablet ? 14 : 12,
                          fontWeight: FontWeight.bold,
                          color: const Color(0xFF0F172A),
                        ),
                      ),
                      if (batch.productName.isNotEmpty && batch.productName != batch.model)
                        Text(
                          batch.productName,
                          style: TextStyle(
                            fontSize: context.isTablet ? 12 : 10.5,
                            color: const Color(0xFF64748B),
                          ),
                        ),
                    ],
                  ),
                ),
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 2),
                  decoration: BoxDecoration(
                    color: Colors.white,
                    borderRadius: BorderRadius.circular(4),
                    border: Border.all(color: const Color(0xFFCBD5E1)),
                  ),
                  child: Text(
                    '${batch.lines.length} / ${batch.quantity} Units',
                    style: TextStyle(
                      fontSize: context.isTablet ? 11.5 : 10,
                      fontWeight: FontWeight.w600,
                      color: const Color(0xFF334155),
                    ),
                  ),
                ),
              ],
            ),
          ),

          // Serials List
          Padding(
            padding: const EdgeInsets.all(8),
            child: batch.lines.isEmpty
                ? const Padding(
                    padding: EdgeInsets.symmetric(vertical: 8),
                    child: Center(
                      child: Text(
                        'No scanned serial numbers recorded for this model',
                        style: TextStyle(
                          fontStyle: FontStyle.italic,
                          fontSize: 11,
                          color: Color(0xFF94A3B8),
                        ),
                      ),
                    ),
                  )
                : _buildSerialsGrid(batch.lines),
          ),
        ],
      ),
    );
  }

  Widget _buildSerialsGrid(List<BillLine> lines) {
    final widgets = lines.asMap().entries.map((e) {
      final idx = e.key + 1;
      final line = e.value;
      return _buildSerialRow(idx, line);
    }).toList();

    if (context.isTablet && lines.length > 1) {
      final rows = <Widget>[];
      for (int i = 0; i < widgets.length; i += 2) {
        final left = widgets[i];
        final right = (i + 1 < widgets.length) ? widgets[i + 1] : null;
        rows.add(
          Padding(
            padding: const EdgeInsets.only(bottom: 6),
            child: Row(
              children: [
                Expanded(child: left),
                const SizedBox(width: 8),
                Expanded(child: right ?? const SizedBox()),
              ],
            ),
          ),
        );
      }
      return Column(children: rows);
    } else {
      return Column(
        children: widgets
            .map((w) => Padding(
                  padding: const EdgeInsets.only(bottom: 6),
                  child: w,
                ))
            .toList(),
      );
    }
  }

  Widget _buildSerialRow(int idx, BillLine line) {
    return Container(
      padding: EdgeInsets.symmetric(
        horizontal: context.isTablet ? 10 : 8,
        vertical: context.isTablet ? 8 : 6,
      ),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(6),
        border: Border.all(color: const Color(0xFFE2E8F0)),
      ),
      child: Row(
        children: [
          Container(
            width: context.isTablet ? 26 : 22,
            height: context.isTablet ? 22 : 18,
            alignment: Alignment.center,
            decoration: BoxDecoration(
              color: const Color(0xFFF1F5F9),
              borderRadius: BorderRadius.circular(4),
            ),
            child: Text(
              '$idx',
              style: TextStyle(
                fontSize: context.isTablet ? 11 : 9.5,
                fontWeight: FontWeight.bold,
                color: const Color(0xFF64748B),
              ),
            ),
          ),
          SizedBox(width: context.isTablet ? 8 : 6),
          Expanded(
            child: SelectableText(
              line.serialText,
              style: TextStyle(
                fontFamily: 'monospace',
                fontSize: context.isTablet ? 13 : 11,
                fontWeight: FontWeight.w600,
                letterSpacing: 0.3,
                color: const Color(0xFF0F172A),
              ),
            ),
          ),
          if (line.unitType != null && line.unitType!.trim().isNotEmpty) ...[
            const SizedBox(width: 6),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
              decoration: BoxDecoration(
                color: line.unitType!.toLowerCase() == 'indoor'
                    ? const Color(0xFFE0F2FE)
                    : line.unitType!.toLowerCase() == 'outdoor'
                        ? const Color(0xFFD1FAE5)
                        : const Color(0xFFF1F5F9),
                borderRadius: BorderRadius.circular(4),
              ),
              child: Text(
                line.unitType!.toUpperCase(),
                style: TextStyle(
                  fontSize: 9,
                  fontWeight: FontWeight.bold,
                  color: line.unitType!.toLowerCase() == 'indoor'
                      ? const Color(0xFF0284C7)
                      : line.unitType!.toLowerCase() == 'outdoor'
                          ? const Color(0xFF059669)
                          : const Color(0xFF64748B),
                ),
              ),
            ),
          ],
          if (line.isCancelled || (_detail?.isCancelled == true && line.isMatched)) ...[
            const SizedBox(width: 6),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1.5),
              decoration: BoxDecoration(
                color: const Color(0xFFFEE2E2),
                borderRadius: BorderRadius.circular(4),
                border: Border.all(color: const Color(0xFFFCA5A5)),
              ),
              child: const Text(
                'RETURNED',
                style: TextStyle(
                  fontSize: 9,
                  fontWeight: FontWeight.bold,
                  color: Color(0xFFDC2626),
                ),
              ),
            ),
          ],
          const SizedBox(width: 4),
          InkWell(
            onTap: () {
              Clipboard.setData(ClipboardData(text: line.serialText));
              TopToast.show(
                context,
                message: 'Copied ${line.serialText}',
                icon: Icons.check_circle_outline,
              );
            },
            borderRadius: BorderRadius.circular(4),
            child: const Padding(
              padding: EdgeInsets.all(4),
              child: Icon(Icons.copy_rounded, size: 14, color: Color(0xFF94A3B8)),
            ),
          ),
        ],
      ),
    );
  }
}

// ─────────────────────────────────────────────────────────────────────────────
//  BillPdfViewerScreen – Interactive PDF Preview with Print & Share actions
// ─────────────────────────────────────────────────────────────────────────────

class BillPdfViewerScreen extends StatefulWidget {
  final BillDetail bill;
  final Uint8List? prebuiltPdfBytes;
  final Future<pw.Document> Function(BillDetail) onBuildPdf;

  const BillPdfViewerScreen({
    super.key,
    required this.bill,
    this.prebuiltPdfBytes,
    required this.onBuildPdf,
  });

  @override
  State<BillPdfViewerScreen> createState() => _BillPdfViewerScreenState();
}

class _BillPdfViewerScreenState extends State<BillPdfViewerScreen> {
  Uint8List? _cachedBytes;

  @override
  void initState() {
    super.initState();
    _cachedBytes = widget.prebuiltPdfBytes;
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFFF1F5F9),
      appBar: AppBar(
        title: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Flexible(
              child: Text(
                'Challan: ${widget.bill.billNumber}',
                style: const TextStyle(fontSize: 16, fontWeight: FontWeight.bold, color: Color(0xFF0F172A)),
                overflow: TextOverflow.ellipsis,
              ),
            ),
            if (widget.bill.isCancelled) ...[
              const SizedBox(width: 8),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                decoration: BoxDecoration(
                  color: const Color(0xFFFEE2E2),
                  borderRadius: BorderRadius.circular(4),
                  border: Border.all(color: const Color(0xFFFCA5A5)),
                ),
                child: const Text(
                  'CANCELLED',
                  style: TextStyle(
                    fontSize: 10,
                    fontWeight: FontWeight.bold,
                    color: Color(0xFFDC2626),
                  ),
                ),
              ),
            ],
          ],
        ),
        backgroundColor: Colors.white,
        elevation: 0,
        iconTheme: const IconThemeData(color: Color(0xFF0F172A)),
        actions: [
          TextButton.icon(
            style: TextButton.styleFrom(
              foregroundColor: widget.bill.isCancelled ? const Color(0xFFDC2626) : const Color(0xFF3C3489),
            ),
            icon: const Icon(Icons.print_outlined, size: 18),
            label: Text(
              widget.bill.isCancelled ? 'Print Cancelled' : 'Office PC',
              style: const TextStyle(fontWeight: FontWeight.bold, fontSize: 13),
            ),
            onPressed: () async {
              final isCancelled = widget.bill.isCancelled;
              final confirmed = await confirmOfficePcPrint(
                context,
                title: isCancelled ? 'Print CANCELLED Challan on Office PC' : 'Print Challan on Office PC',
                message: isCancelled
                    ? 'Notice: Challan #${widget.bill.billNumber} was CANCELLED.\n\nAre you sure you want to send this CANCELLED challan to the Office PC printer?'
                    : 'Are you sure you want to send Challan #${widget.bill.billNumber} to the Office PC printer?',
                documentName: 'Challan #${widget.bill.billNumber}${isCancelled ? ' (CANCELLED)' : ''}',
              );
              if (!confirmed || !context.mounted) return;

              try {
                ScaffoldMessenger.of(context).showSnackBar(
                  const SnackBar(
                    content: Text('Sending bill to Office PC Printer via Tailscale...'),
                    duration: Duration(seconds: 2),
                  ),
                );
                final bytes = _cachedBytes ?? await (await widget.onBuildPdf(widget.bill)).save();
                final res = await ApiService().printRawPdf(
                  pdfBytes: bytes,
                  jobName: 'Challan ${widget.bill.billNumber}',
                );
                if (context.mounted) {
                  TopToast.show(context, message: res['message'] ?? 'Printed to Office PC!');
                }
              } catch (e) {
                if (context.mounted) {
                  TopToast.show(
                    context,
                    message: 'Print failed: ${e.toString().replaceAll('Exception: ', '')}',
                    backgroundColor: const Color(0xFFEF4444),
                    icon: Icons.error_outline_rounded,
                  );
                }
              }
            },
          ),
          const SizedBox(width: 6),
        ],
      ),
      body: PdfPreview(
        build: (format) async {
          if (_cachedBytes != null) return _cachedBytes!;
          final doc = await widget.onBuildPdf(widget.bill);
          _cachedBytes = await doc.save();
          return _cachedBytes!;
        },
        maxPageWidth: 700,
        dpi: 144,
        dynamicLayout: false,
        pdfFileName: 'Bill_${widget.bill.billNumber}.pdf',
        canChangeOrientation: false,
        canChangePageFormat: false,
        canDebug: false,
        allowPrinting: true,
        allowSharing: true,
        loadingWidget: const Center(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              CircularProgressIndicator(color: Color(0xFF3C3489)),
              SizedBox(height: 12),
              Text(
                'Rendering Challan PDF...',
                style: TextStyle(color: Color(0xFF64748B), fontSize: 13),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

