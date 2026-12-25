import 'package:flutter/material.dart';
import '../models/models.dart';
import '../services/api_service.dart';
import 'responsive_utils.dart';
import 'uppercase_formatter.dart';

/// Shows a lightweight dialog on mobile to add a new Product Model
/// (Model Number + Unit Type only; Admin maps official Brand & Category from Tally).
/// Returns the newly created [Product], or `null` if cancelled.
Future<Product?> showAddProductDialog(
  BuildContext context, {
  String? initialModel,
  String? initialBrand,
}) {
  return showDialog<Product>(
    context: context,
    barrierDismissible: false,
    builder: (ctx) => AddProductDialog(
      initialModel: initialModel,
      initialBrand: initialBrand,
    ),
  );
}

class AddProductDialog extends StatefulWidget {
  final String? initialModel;
  final String? initialBrand;

  const AddProductDialog({
    super.key,
    this.initialModel,
    this.initialBrand,
  });

  @override
  State<AddProductDialog> createState() => _AddProductDialogState();
}

class _AddProductDialogState extends State<AddProductDialog> {
  final _formKey = GlobalKey<FormState>();
  final ApiService _api = ApiService();

  late final TextEditingController _modelController;

  bool? _isDualSerial;
  bool _unitTypeError = false;
  bool _isSubmitting = false;
  String? _errorMessage;

  @override
  void initState() {
    super.initState();
    _modelController = TextEditingController(text: (widget.initialModel ?? '').toUpperCase());
  }

  @override
  void dispose() {
    _modelController.dispose();
    super.dispose();
  }

  Future<void> _submit() async {
    setState(() {
      _errorMessage = null;
      _unitTypeError = false;
    });

    final formValid = _formKey.currentState!.validate();
    if (_isDualSerial == null) {
      setState(() {
        _unitTypeError = true;
        _errorMessage ??= 'Please select Single Unit or Dual Unit.';
      });
    }
    if (!formValid || _isDualSerial == null) {
      return;
    }

    final model = _modelController.text.trim().toUpperCase();
    setState(() => _isSubmitting = true);

    try {
      final newProduct = await _api.createProduct(
        model: model,
        hasDualSerial: _isDualSerial,
      );

      if (!mounted) return;
      Navigator.of(context).pop(newProduct);
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _errorMessage = e.toString().replaceAll('Exception: ', '');
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final isTablet = context.isTablet;
    final mediaQuery = MediaQuery.of(context);
    final availableHeight = mediaQuery.size.height - mediaQuery.viewInsets.bottom - (isTablet ? 48 : 24);

    return Dialog(
      backgroundColor: Colors.transparent,
      insetPadding: EdgeInsets.symmetric(
        horizontal: isTablet ? 80 : 18,
        vertical: isTablet ? 24 : 12,
      ),
      child: Center(
        child: ConstrainedBox(
          constraints: BoxConstraints(
            maxWidth: isTablet ? 520 : 440,
            maxHeight: availableHeight > 260 ? availableHeight : 260,
          ),
          child: Container(
            decoration: BoxDecoration(
              color: Colors.white,
              borderRadius: BorderRadius.circular(isTablet ? 24 : 18),
              boxShadow: [
                BoxShadow(
                  color: Colors.black.withValues(alpha: 0.14),
                  blurRadius: 24,
                  offset: const Offset(0, 8),
                ),
              ],
            ),
            child: ClipRRect(
              borderRadius: BorderRadius.circular(isTablet ? 24 : 18),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  // Header Banner
                  Container(
                    padding: const EdgeInsets.fromLTRB(20, 18, 16, 18),
                    decoration: const BoxDecoration(
                      gradient: LinearGradient(
                        colors: [Color(0xFF28235C), Color(0xFF3C3489)],
                        begin: Alignment.topLeft,
                        end: Alignment.bottomRight,
                      ),
                    ),
                    child: Row(
                      children: [
                        Container(
                          padding: const EdgeInsets.all(8),
                          decoration: BoxDecoration(
                            color: Colors.white.withValues(alpha: 0.15),
                            borderRadius: BorderRadius.circular(10),
                          ),
                          child: const Icon(
                            Icons.post_add_rounded,
                            color: Colors.white,
                            size: 20,
                          ),
                        ),
                        const SizedBox(width: 12),
                        const Expanded(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text(
                                'Add New Model',
                                style: TextStyle(
                                  color: Colors.white,
                                  fontSize: 16,
                                  fontWeight: FontWeight.bold,
                                ),
                              ),
                              SizedBox(height: 2),
                              Text(
                                'Admin will assign Brand & Category from Tally',
                                style: TextStyle(
                                  color: Color(0xFFC7D2FE),
                                  fontSize: 11,
                                ),
                              ),
                            ],
                          ),
                        ),
                        IconButton(
                          icon: const Icon(Icons.close, color: Colors.white70, size: 20),
                          onPressed: _isSubmitting ? null : () => Navigator.of(context).pop(),
                        ),
                      ],
                    ),
                  ),

                  // Scrollable Form Body
                  Flexible(
                    child: SingleChildScrollView(
                      keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
                      padding: const EdgeInsets.all(20),
                      child: Form(
                        key: _formKey,
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            if (_errorMessage != null) ...[
                              Container(
                                padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
                                margin: const EdgeInsets.only(bottom: 14),
                                decoration: BoxDecoration(
                                  color: const Color(0xFFFEF2F2),
                                  borderRadius: BorderRadius.circular(10),
                                  border: Border.all(color: const Color(0xFFFCA5A5)),
                                ),
                                child: Row(
                                  children: [
                                    const Icon(Icons.error_outline, size: 16, color: Color(0xFFDC2626)),
                                    const SizedBox(width: 8),
                                    Expanded(
                                      child: Text(
                                        _errorMessage!,
                                        style: const TextStyle(fontSize: 12, color: Color(0xFFDC2626)),
                                      ),
                                    ),
                                  ],
                                ),
                              ),
                            ],

                            Container(
                              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
                              margin: const EdgeInsets.only(bottom: 14),
                              decoration: BoxDecoration(
                                color: const Color(0xFFFFFBEB),
                                borderRadius: BorderRadius.circular(10),
                                border: Border.all(color: const Color(0xFFFDE68A)),
                              ),
                              child: const Row(
                                children: [
                                  Icon(Icons.info_outline_rounded, size: 16, color: Color(0xFFD97706)),
                                  SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      'Only Model Number & Unit Type are needed here. Brand and Category are linked automatically when Admin verifies from Tally.',
                                      style: TextStyle(fontSize: 11.5, color: Color(0xFF92400E)),
                                    ),
                                  ),
                                ],
                              ),
                            ),

                            // MODEL NUMBER *
                            const Text(
                              'MODEL NUMBER *',
                              style: TextStyle(
                                fontSize: 11,
                                fontWeight: FontWeight.bold,
                                color: Color(0xFF64748B),
                                letterSpacing: 0.5,
                              ),
                            ),
                            const SizedBox(height: 6),
                            TextFormField(
                              controller: _modelController,
                              textCapitalization: TextCapitalization.characters,
                              inputFormatters: const [UpperCaseTextFormatter()],
                              style: const TextStyle(fontSize: 13),
                              decoration: InputDecoration(
                                hintText: 'e.g. GXI 360, SPLIT 1.5T',
                                hintStyle: const TextStyle(fontSize: 13, color: Color(0xFF94A3B8)),
                                filled: true,
                                fillColor: const Color(0xFFF8FAFC),
                                contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                                border: OutlineInputBorder(
                                  borderRadius: BorderRadius.circular(12),
                                  borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                                ),
                                enabledBorder: OutlineInputBorder(
                                  borderRadius: BorderRadius.circular(12),
                                  borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                                ),
                              ),
                              validator: (val) {
                                if (val == null || val.trim().isEmpty) {
                                  return 'Model number is required';
                                }
                                return null;
                              },
                            ),

                            const SizedBox(height: 16),

                            // UNIT TYPE * (Mandatory Single vs Dual)
                            const Text(
                              'UNIT TYPE *',
                              style: TextStyle(
                                fontSize: 11,
                                fontWeight: FontWeight.bold,
                                color: Color(0xFF64748B),
                                letterSpacing: 0.5,
                              ),
                            ),
                            const SizedBox(height: 6),
                            Row(
                              children: [
                                Expanded(
                                  child: _buildUnitTypeOption(
                                    label: 'Single Unit',
                                    subtitle: '1 Serial per item',
                                    value: false,
                                    activeColor: const Color(0xFF2563EB),
                                    activeBg: const Color(0xFFEFF6FF),
                                  ),
                                ),
                                const SizedBox(width: 10),
                                Expanded(
                                  child: _buildUnitTypeOption(
                                    label: 'Dual Unit',
                                    subtitle: '2 Serials (Indoor + Outdoor)',
                                    value: true,
                                    activeColor: const Color(0xFF7E22CE),
                                    activeBg: const Color(0xFFFAF5FF),
                                  ),
                                ),
                              ],
                            ),
                            if (_unitTypeError && _isDualSerial == null) ...[
                              const SizedBox(height: 6),
                              const Text(
                                'Please select Single Unit or Dual Unit',
                                style: TextStyle(fontSize: 11.5, color: Color(0xFFDC2626)),
                              ),
                            ],
                          ],
                        ),
                      ),
                    ),
                  ),

                  // Action Buttons Footer
                  Container(
                    padding: const EdgeInsets.fromLTRB(20, 12, 20, 16),
                    decoration: const BoxDecoration(
                      color: Colors.white,
                      border: Border(top: BorderSide(color: Color(0xFFF1F5F9))),
                    ),
                    child: Row(
                      children: [
                        Expanded(
                          child: OutlinedButton(
                            style: OutlinedButton.styleFrom(
                              padding: const EdgeInsets.symmetric(vertical: 13),
                              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                              side: const BorderSide(color: Color(0xFFCBD5E1)),
                            ),
                            onPressed: _isSubmitting ? null : () => Navigator.pop(context),
                            child: const Text('Cancel', style: TextStyle(color: Color(0xFF475569), fontWeight: FontWeight.w600)),
                          ),
                        ),
                        const SizedBox(width: 12),
                        Expanded(
                          child: ElevatedButton.icon(
                            style: ElevatedButton.styleFrom(
                              padding: const EdgeInsets.symmetric(vertical: 13),
                              backgroundColor: const Color(0xFF3C3489),
                              foregroundColor: Colors.white,
                              elevation: 0,
                              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                            ),
                            icon: _isSubmitting ? null : const Icon(Icons.add_circle_outline, size: 18),
                            label: _isSubmitting
                                ? const SizedBox(
                                    width: 18,
                                    height: 18,
                                    child: CircularProgressIndicator(color: Colors.white, strokeWidth: 2),
                                  )
                                : const Text('Add Model', style: TextStyle(fontWeight: FontWeight.bold, fontSize: 13)),
                            onPressed: _isSubmitting ? null : _submit,
                          ),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildUnitTypeOption({
    required String label,
    required String subtitle,
    required bool value,
    required Color activeColor,
    required Color activeBg,
  }) {
    final isSelected = _isDualSerial == value;
    final borderColor = isSelected
        ? activeColor
        : (_unitTypeError ? const Color(0xFFEF4444) : const Color(0xFFCBD5E1));

    return Material(
      color: Colors.transparent,
      child: InkWell(
        onTap: _isSubmitting
            ? null
            : () => setState(() {
                  _isDualSerial = value;
                  _unitTypeError = false;
                  if (_errorMessage == 'Please select Single Unit or Dual Unit.') {
                    _errorMessage = null;
                  }
                }),
        borderRadius: BorderRadius.circular(12),
        child: Container(
          padding: const EdgeInsets.all(11),
          decoration: BoxDecoration(
            color: isSelected ? activeBg : const Color(0xFFF8FAFC),
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: borderColor, width: isSelected ? 2 : 1),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Icon(
                    isSelected
                        ? Icons.radio_button_checked_rounded
                        : Icons.radio_button_unchecked_rounded,
                    size: 17,
                    color: isSelected ? activeColor : const Color(0xFF94A3B8),
                  ),
                  const SizedBox(width: 6),
                  Expanded(
                    child: Text(
                      label,
                      style: const TextStyle(
                        fontSize: 13,
                        fontWeight: FontWeight.bold,
                        color: Color(0xFF1E293B),
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 4),
              Text(
                subtitle,
                style: const TextStyle(
                  fontSize: 10.5,
                  color: Color(0xFF64748B),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
