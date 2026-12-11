import 'package:flutter/material.dart';
import '../models/models.dart';
import '../services/api_service.dart';
import 'responsive_utils.dart';
import 'uppercase_formatter.dart';

/// Shows a dialog to add a new Product Model matching the Master Product Catalog.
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

  late final TextEditingController _brandController;
  late final TextEditingController _modelController;

  List<Category> _categories = [];
  Category? _selectedCategory;
  bool _loadingCategories = true;
  bool? _isDualSerial;
  bool _unitTypeError = false;

  List<String> _previouslyAddedBrands = [];
  bool _loadingBrands = true;
  bool _hideBrandSuggestions = false;

  bool _isSubmitting = false;
  String? _errorMessage;

  @override
  void initState() {
    super.initState();
    _brandController = TextEditingController(text: (widget.initialBrand ?? '').toUpperCase());
    _modelController = TextEditingController(text: (widget.initialModel ?? '').toUpperCase());
    _loadData();
  }

  @override
  void dispose() {
    _brandController.dispose();
    _modelController.dispose();
    super.dispose();
  }

  Future<void> _loadData() async {
    await Future.wait([
      _loadCategories(),
      _loadBrands(),
    ]);
  }

  Future<void> _loadCategories() async {
    try {
      final list = await _api.getCategories();
      if (mounted) {
        setState(() {
          _categories = list;
          _loadingCategories = false;
        });
      }
    } catch (_) {
      if (mounted) {
        setState(() => _loadingCategories = false);
      }
    }
  }

  Future<void> _loadBrands() async {
    try {
      final list = await _api.getBrands();
      final seen = <String>{};
      final normalized = <String>[];
      for (final raw in list) {
        final clean = raw.trim().toUpperCase();
        if (clean.isNotEmpty && seen.add(clean)) {
          normalized.add(clean);
        }
      }
      normalized.sort();
      if (mounted) {
        setState(() {
          _previouslyAddedBrands = normalized;
          _loadingBrands = false;
        });
      }
    } catch (_) {
      if (mounted) {
        setState(() => _loadingBrands = false);
      }
    }
  }

  List<String> _matchingBrands(String rawQuery) {
    final q = rawQuery.trim().toUpperCase();
    if (q.isEmpty) return _previouslyAddedBrands;
    final prefix = <String>[];
    final partial = <String>[];
    for (final brand in _previouslyAddedBrands) {
      if (brand.startsWith(q)) {
        prefix.add(brand);
      } else if (brand.contains(q)) {
        partial.add(brand);
      }
    }
    return [...prefix, ...partial];
  }

  void _selectBrand(String brand) {
    final upper = brand.toUpperCase();
    setState(() {
      _brandController.value = TextEditingValue(
        text: upper,
        selection: TextSelection.collapsed(offset: upper.length),
      );
      _hideBrandSuggestions = true;
    });
  }

  Future<void> _quickCreateCategory() async {
    final nameCtrl = TextEditingController();
    bool dualSerial = false;

    final created = await showDialog<Category>(
      context: context,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setDialogState) => AlertDialog(
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
          title: const Text('New Category', style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              TextField(
                controller: nameCtrl,
                autofocus: true,
                textCapitalization: TextCapitalization.characters,
                inputFormatters: const [UpperCaseTextFormatter()],
                decoration: const InputDecoration(
                  labelText: 'Category Name',
                  hintText: 'e.g. MICROWAVE, AIR COOLER',
                  border: OutlineInputBorder(),
                ),
              ),
              const SizedBox(height: 12),
              SwitchListTile(
                contentPadding: EdgeInsets.zero,
                title: const Text('Dual Serial (Indoor / Outdoor)', style: TextStyle(fontSize: 13)),
                value: dualSerial,
                onChanged: (v) => setDialogState(() => dualSerial = v),
              ),
            ],
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(ctx),
              child: const Text('Cancel'),
            ),
            ElevatedButton(
              style: ElevatedButton.styleFrom(
                backgroundColor: const Color(0xFF3C3489),
                foregroundColor: Colors.white,
              ),
              onPressed: () async {
                final name = nameCtrl.text.trim().toUpperCase();
                if (name.isEmpty) return;
                try {
                  final cat = await _api.createCategory(name: name, hasDualSerial: dualSerial);
                  if (ctx.mounted) Navigator.pop(ctx, cat);
                } catch (e) {
                  if (ctx.mounted) {
                    ScaffoldMessenger.of(ctx).showSnackBar(
                      SnackBar(content: Text('Failed: $e'), backgroundColor: Colors.red),
                    );
                  }
                }
              },
              child: const Text('Add Category'),
            ),
          ],
        ),
      ),
    );

    if (created != null && mounted) {
      setState(() {
        _categories.add(created);
        _selectedCategory = created;
      });
    }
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

    if (_selectedCategory == null) {
      setState(() => _errorMessage = 'Please select a product category.');
      return;
    }

    final brand = _brandController.text.trim().toUpperCase();
    final model = _modelController.text.trim().toUpperCase();

    setState(() => _isSubmitting = true);

    try {
      final newProduct = await _api.createProduct(
        brand: brand,
        model: model,
        categoryId: _selectedCategory!.id,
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
            maxWidth: isTablet ? 560 : 440,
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
                  // Header Banner (Fixed)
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
                                  'Add Product Model',
                                  style: TextStyle(
                                    color: Colors.white,
                                    fontSize: 16,
                                    fontWeight: FontWeight.bold,
                                  ),
                                ),
                                SizedBox(height: 2),
                                Text(
                                  'Global Logistics Master Product Catalog',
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

                            // BRAND NAME *
                            const Text(
                              'BRAND NAME *',
                              style: TextStyle(
                                fontSize: 11,
                                fontWeight: FontWeight.bold,
                                color: Color(0xFF64748B),
                                letterSpacing: 0.5,
                              ),
                            ),
                            const SizedBox(height: 6),
                            TextFormField(
                              controller: _brandController,
                              textCapitalization: TextCapitalization.characters,
                              inputFormatters: const [UpperCaseTextFormatter()],
                              style: const TextStyle(fontSize: 13),
                              onChanged: (_) {
                                setState(() {
                                  _hideBrandSuggestions = false;
                                });
                              },
                              decoration: InputDecoration(
                                hintText: 'e.g. VOLTAS, LG, SAMSUNG, DAIKIN',
                                hintStyle: const TextStyle(fontSize: 13, color: Color(0xFF94A3B8)),
                                filled: true,
                                fillColor: const Color(0xFFF8FAFC),
                                contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                                suffixIcon: _brandController.text.isNotEmpty
                                    ? IconButton(
                                        icon: const Icon(Icons.close_rounded, size: 18, color: Color(0xFF94A3B8)),
                                        tooltip: 'Clear brand',
                                        onPressed: () {
                                          setState(() {
                                            _brandController.clear();
                                            _hideBrandSuggestions = false;
                                          });
                                        },
                                      )
                                    : null,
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
                                  return 'Brand name is required';
                                }
                                return null;
                              },
                            ),

                            // Dynamic recommended brands fetched from previously added products
                            const SizedBox(height: 6),
                            if (_loadingBrands)
                              const Padding(
                                padding: EdgeInsets.symmetric(vertical: 4),
                                child: Text('Loading brand suggestions...', style: TextStyle(fontSize: 11, color: Color(0xFF94A3B8))),
                              )
                            else if (_previouslyAddedBrands.isNotEmpty)
                              Builder(
                                builder: (context) {
                                  final typed = _brandController.text.trim().toUpperCase();
                                  final matches = _matchingBrands(typed);
                                  final showDropdown = typed.isNotEmpty &&
                                      !_hideBrandSuggestions &&
                                      matches.isNotEmpty &&
                                      !(matches.length == 1 && matches.first == typed);

                                  if (showDropdown) {
                                    return Container(
                                      constraints: const BoxConstraints(maxHeight: 165),
                                      decoration: BoxDecoration(
                                        color: Colors.white,
                                        borderRadius: BorderRadius.circular(12),
                                        border: Border.all(color: const Color(0xFFC7D2FE)),
                                        boxShadow: [
                                          BoxShadow(
                                            color: Colors.black.withValues(alpha: 0.06),
                                            blurRadius: 10,
                                            offset: const Offset(0, 4),
                                          ),
                                        ],
                                      ),
                                      child: ClipRRect(
                                        borderRadius: BorderRadius.circular(12),
                                        child: ListView.separated(
                                          shrinkWrap: true,
                                          padding: EdgeInsets.zero,
                                          itemCount: matches.length,
                                          separatorBuilder: (_, _) => const Divider(height: 1, color: Color(0xFFF1F5F9)),
                                          itemBuilder: (ctx, idx) {
                                            final brand = matches[idx];
                                            final isExact = brand == typed;
                                            return InkWell(
                                              onTap: () => _selectBrand(brand),
                                              child: Padding(
                                                padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
                                                child: Row(
                                                  children: [
                                                    Icon(
                                                      isExact ? Icons.check_circle_rounded : Icons.history_rounded,
                                                      size: 15,
                                                      color: isExact ? const Color(0xFF059669) : const Color(0xFF3C3489),
                                                    ),
                                                    const SizedBox(width: 8),
                                                    Expanded(
                                                      child: Text(
                                                        brand,
                                                        style: TextStyle(
                                                          fontSize: 12.5,
                                                          fontWeight: isExact ? FontWeight.bold : FontWeight.w600,
                                                          color: const Color(0xFF0F172A),
                                                        ),
                                                      ),
                                                    ),
                                                    const Text(
                                                      'Tap to select',
                                                      style: TextStyle(
                                                        fontSize: 10,
                                                        color: Color(0xFF94A3B8),
                                                      ),
                                                    ),
                                                  ],
                                                ),
                                              ),
                                            );
                                          },
                                        ),
                                      ),
                                    );
                                  }

                                  return Column(
                                    crossAxisAlignment: CrossAxisAlignment.start,
                                    children: [
                                      const Text(
                                        'PREVIOUSLY ADDED BRANDS:',
                                        style: TextStyle(
                                          fontSize: 9.5,
                                          fontWeight: FontWeight.w700,
                                          color: Color(0xFF94A3B8),
                                          letterSpacing: 0.4,
                                        ),
                                      ),
                                      const SizedBox(height: 4),
                                      SingleChildScrollView(
                                        scrollDirection: Axis.horizontal,
                                        child: Row(
                                          children: _previouslyAddedBrands.map((b) {
                                            final isSelected = typed == b;
                                            return Padding(
                                              padding: const EdgeInsets.only(right: 6),
                                              child: ActionChip(
                                                label: Text(
                                                  b,
                                                  style: TextStyle(
                                                    fontSize: 11,
                                                    fontWeight: isSelected ? FontWeight.bold : FontWeight.w500,
                                                    color: isSelected ? Colors.white : const Color(0xFF334155),
                                                  ),
                                                ),
                                                backgroundColor: isSelected ? const Color(0xFF3C3489) : const Color(0xFFF1F5F9),
                                                side: BorderSide(
                                                  color: isSelected ? const Color(0xFF3C3489) : const Color(0xFFE2E8F0),
                                                ),
                                                padding: const EdgeInsets.symmetric(horizontal: 4),
                                                visualDensity: VisualDensity.compact,
                                                onPressed: () => _selectBrand(b),
                                              ),
                                            );
                                          }).toList(),
                                        ),
                                      ),
                                    ],
                                  );
                                },
                              ),

                            const SizedBox(height: 14),

                            // CATEGORY * with + New Category Button
                            Row(
                              mainAxisAlignment: MainAxisAlignment.spaceBetween,
                              children: [
                                const Text(
                                  'CATEGORY *',
                                  style: TextStyle(
                                    fontSize: 11,
                                    fontWeight: FontWeight.bold,
                                    color: Color(0xFF64748B),
                                    letterSpacing: 0.5,
                                  ),
                                ),
                                InkWell(
                                  onTap: _quickCreateCategory,
                                  borderRadius: BorderRadius.circular(6),
                                  child: const Padding(
                                    padding: EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                                    child: Row(
                                      mainAxisSize: MainAxisSize.min,
                                      children: [
                                        Icon(Icons.add, size: 13, color: Color(0xFF3C3489)),
                                        SizedBox(width: 2),
                                        Text(
                                          'New Category',
                                          style: TextStyle(
                                            fontSize: 11,
                                            fontWeight: FontWeight.bold,
                                            color: Color(0xFF3C3489),
                                          ),
                                        ),
                                      ],
                                    ),
                                  ),
                                ),
                              ],
                            ),
                            const SizedBox(height: 6),
                            if (_loadingCategories)
                              const Padding(
                                padding: EdgeInsets.symmetric(vertical: 8),
                                child: Center(child: SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2))),
                              )
                            else
                              Container(
                                padding: const EdgeInsets.symmetric(horizontal: 14),
                                decoration: BoxDecoration(
                                  color: const Color(0xFFF8FAFC),
                                  borderRadius: BorderRadius.circular(12),
                                  border: Border.all(color: const Color(0xFFE2E8F0)),
                                ),
                                child: DropdownButtonHideUnderline(
                                  child: DropdownButton<Category>(
                                    value: _selectedCategory,
                                    isExpanded: true,
                                    hint: const Text('Select Category', style: TextStyle(fontSize: 13, color: Color(0xFF94A3B8))),
                                    items: _categories.map((c) {
                                      return DropdownMenuItem<Category>(
                                        value: c,
                                        child: Text(
                                          c.hasDualSerial ? '${c.name} (Dual Unit)' : c.name,
                                          style: const TextStyle(fontSize: 13, color: Color(0xFF0F172A)),
                                        ),
                                      );
                                    }).toList(),
                                    onChanged: (cat) => setState(() => _selectedCategory = cat),
                                  ),
                                ),
                              ),

                            const SizedBox(height: 14),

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

                            const SizedBox(height: 14),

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

                  // Action Buttons Footer (Pinned at bottom, ALWAYS VISIBLE ABOVE KEYBOARD!)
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
