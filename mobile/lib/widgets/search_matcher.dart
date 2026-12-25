import '../models/models.dart';

/// Matches [query] against [fields] while ignoring extra spaces,
/// omitted spaces (e.g. "GXI360" matches "GXI 360"), and multi-word ordering.
bool matchesFlexibleSearch(String query, Iterable<String?> fields) {
  final q = query.trim().toLowerCase();
  if (q.isEmpty) return true;

  final nonEmpty = fields
      .whereType<String>()
      .map((s) => s.trim().toLowerCase())
      .where((s) => s.isNotEmpty)
      .toList();
  if (nonEmpty.isEmpty) return false;

  final rawCombined = nonEmpty.join(' ');
  final compactCombined = rawCombined.replaceAll(RegExp(r'\s+'), '');
  final compactQuery = q.replaceAll(RegExp(r'\s+'), '');

  if (compactQuery.isNotEmpty && compactCombined.contains(compactQuery)) {
    return true;
  }

  final tokens = q.split(RegExp(r'\s+')).where((t) => t.isNotEmpty);
  return tokens.every(
    (t) => rawCombined.contains(t) || compactCombined.contains(t),
  );
}

bool matchesProductSearch(Product p, String query) {
  return matchesFlexibleSearch(query, [p.name, p.brand, p.model, p.sku]);
}

bool matchesShopSearch(Shop s, String query) {
  return matchesFlexibleSearch(query, [s.name, s.city]);
}
