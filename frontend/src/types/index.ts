export type UserRole = "admin" | "staff";

export interface User {
  id: string;
  username: string;
  full_name: string;
  role: UserRole;
  is_active: boolean;
  created_at: string;
}

export interface Device {
  id: string;
  device_uid: string;
  label?: string | null;
  approved_by_id?: string | null;
  approved_at?: string | null;
  is_active: boolean;
  created_at: string;
}

export interface Category {
  id: string;
  name: string;
  has_dual_serial?: boolean;
  is_active: boolean;
  tally_guid?: string | null;
  tally_parent_group?: string | null;
  source?: string;
  created_at: string;
  product_count: number;
  deactivated_product_count?: number;
}

export interface PaginatedProductResponse {
  items: Product[];
  total: number;
  limit: number;
  offset: number;
  active_count: number;
  deactivated_count: number;
}

export interface Product {
  id: string;
  name: string;
  sku?: string | null;
  category_id: string;
  category_name?: string | null;
  has_dual_serial?: boolean;
  brand: string;
  model: string;
  size_capacity?: string | null;
  unit: string;
  serial_number_required: boolean;
  description?: string | null;
  opening_stock_qty: number;
  current_stock_qty: number;
  dispatched_qty?: number;
  has_had_inward: boolean;
  is_active: boolean;
  out_of_stock_reminder: boolean;
  stock_status_label: string;
  tally_guid?: string | null;
  tally_part_number?: string | null;
  source?: string;
  created_at: string;
  updated_at: string;
}

export interface ProductSerialItem {
  id: string;
  serial_number: string;
  status: string;
  status_label: string;
  unit_type?: string | null;
  inward_date?: string | null;
  inward_ref?: string | null;
  inward_type?: string | null;
  shop_name?: string | null;
  shop_city?: string | null;
  outward_date?: string | null;
  delivery_ref?: string | null;
  scanned_at: string;
  is_tracked: boolean;
}

export interface Shop {
  id: string;
  name: string;
  city?: string | null;
  phone?: string | null;
  gstin?: string | null;
  address?: string | null;
  state?: string | null;
  pincode?: string | null;
  contact_person?: string | null;
  email?: string | null;
  tally_guid?: string | null;
  source?: string;
  is_active: boolean;
  created_at: string;
  updated_at: string;
  total_dispatched_count: number;
}

export interface ShopDispatchedSerial {
  serial_text: string;
  product_id: string;
  product_name: string;
  brand: string;
  model: string;
  transaction_date: string;
  delivery_reference?: string | null;
  is_matched: boolean;
  is_flagged_for_review: boolean;
  status_label: string;
}

export interface ShopExcelColumnsResponse {
  filename: string;
  columns: string[];
  suggested_column?: string | null;
  sample_preview: string[];
}

export interface ShopExcelImportResponse {
  column_used: string;
  total_rows_scanned: number;
  unique_shops_found: number;
  newly_created_count: number;
  already_existing_count: number;
  new_shops: string[];
  existing_shops: string[];
}

export interface NeedsAttentionPills {
  out_of_stock_models: number;
  flagged_outward_reviews: number;
  damaged_units: number;
  under_repair_units: number;
  pending_devices: number;
  pending_inward_verifications?: number;
  all_clear: boolean;
}

export interface InwardBatchItem {
  id: string;
  product_id: string;
  product_name: string;
  brand: string;
  model: string;
  inward_type: "stock_in" | "return" | "damaged" | string;
  invoice_reference?: string | null;
  transaction_date: string;
  quantity: number;
  received_by_user_id: string;
  received_by_name: string;
  device_id?: string | null;
  device_label?: string | null;
  remarks?: string | null;
  created_at: string;
  serials: string[];
  unit_types?: Record<string, string> | null;
  verification_status: string;
  verified_by_user_id?: string | null;
  verified_at?: string | null;
  rejection_reason?: string | null;
  category_id?: string | null;
  category_name?: string | null;
  has_dual_serial?: boolean | null;
  product_source?: string | null;
}

export interface OverviewSummary {
  tracked_items_on_shelves: number;
  received_since_golive: number;
  inward_today: number;
  outward_today: number;
  recorded_only_today: number;
  needs_attention: NeedsAttentionPills;
}

export interface StockByModelItem {
  product_id: string;
  name: string;
  brand: string;
  model: string;
  category_name: string;
  sku?: string | null;
  available_count: number;
  dispatched_count: number;
  damaged_count: number;
  total_received: number;
  unmatched_dispatched_count: number;
  current_stock_qty: number;
  out_of_stock_reminder: boolean;
  reminder_label?: string | null;
  available_serials?: string[];
}

export interface StockByCategoryItem {
  category_id: string;
  category_name: string;
  total_models: number;
  in_stock_models: number;
  out_of_stock_models: number;
  current_stock_qty: number;
  available_count: number;
  dispatched_count: number;
  damaged_count: number;
  total_received: number;
  unmatched_dispatched_count: number;
}

export interface TodayTimelineItem {
  id: string;
  timestamp: string;
  action: string;
  serial_number: string;
  product_name: string;
  shop_name?: string | null;
  user_name: string;
  dot_color: "green" | "amber" | "red" | "indigo";
  description: string;
}

export interface RecentActivityItem {
  id: string;
  timestamp: string;
  action: string;
  title: string;
  serial_number: string;
  product_name: string;
  model?: string | null;
  shop_name?: string | null;
  user_name: string;
  dot_color: "green" | "amber" | "red" | "indigo";
}

export interface SerialHistoryItem {
  id: string;
  created_at: string;
  action: string;
  from_status?: string | null;
  to_status?: string | null;
  shop_id?: string | null;
  shop_name?: string | null;
  shop_city?: string | null;
  is_matched?: boolean | null;
  user_name: string;
  remarks?: string | null;
}

export interface SerialDetail {
  serial_number: string;
  serial_number_id?: string | null;
  is_tracked: boolean;
  status?: string | null;
  product_id?: string | null;
  product_name?: string | null;
  brand?: string | null;
  model?: string | null;
  category_name?: string | null;
  unit_type?: string | null;
  last_shop_id?: string | null;
  last_shop_name?: string | null;
  last_shop_city?: string | null;
  status_label: string;
  history: SerialHistoryItem[];
  is_damaged?: boolean;
  is_dispatched_damaged?: boolean;
  flag_reason?: string | null;
}

export interface SerialListItem {
  serial_number: string;
  serial_number_id?: string | null;
  brand: string;
  model: string;
  product_name: string;
  category_name?: string | null;
  status: string;
  status_label: string;
  flow_type: "inward" | "outward";
  transaction_date?: string | null;
  created_at: string;
  shop_name?: string | null;
  shop_city?: string | null;
  reference?: string | null;
  bill_number?: string | null;
  delivery_reference?: string | null;
  is_matched: boolean;
  unit_type?: string | null;
  is_damaged?: boolean;
  is_dispatched_damaged?: boolean;
  flag_reason?: string | null;
}

export interface SerialListResponse {
  total: number;
  total_inward?: number;
  total_outward?: number;
  total_damaged?: number;
  items: SerialListItem[];
}

export interface AuditLogItem {
  id: string;
  created_at: string;
  user_id?: string | null;
  user_name?: string | null;
  device_id?: string | null;
  device_label?: string | null;
  action: string;
  entity_type: string;
  entity_id?: string | null;
  details?: Record<string, any> | null;
  ip_address?: string | null;
}

export interface StockOutReportItem {
  id: string;
  transaction_date: string;
  serial_number: string;
  unit_type?: string | null;
  product_name: string;
  brand: string;
  model: string;
  shop_name: string;
  shop_city: string;
  delivery_reference?: string | null;
  is_matched: boolean;
  status_label: string;
  dispatcher_name: string;
}

export interface DamagedReportItem {
  id: string;
  serial_number: string;
  unit_type?: string | null;
  product_name: string;
  brand: string;
  model: string;
  status: string;
  last_shop_name?: string | null;
  updated_at: string;
}

export interface BillLineItem {
  id: string;
  serial_text: string;
  serial_number_id?: string | null;
  is_matched: boolean;
  is_flagged_for_review: boolean;
  flag_reason?: string | null;
  unit_type?: string | null;
  status_label: string;
  is_cancelled?: boolean;
}

export interface BillBatchSummary {
  batch_id: string;
  product_id: string;
  product_name: string;
  brand: string;
  model: string;
  quantity: number;
  matched_count: number;
  unmatched_count: number;
  flagged_count: number;
  is_cancelled?: boolean;
  lines: BillLineItem[];
}

export interface BillDetail {
  bill_number: string;
  shop_id: string;
  shop_name: string;
  shop_city: string;
  shop_gstin?: string | null;
  shop_address?: string | null;
  shop_state?: string | null;
  shop_pincode?: string | null;
  shop_phone?: string | null;
  shop_contact_person?: string | null;
  vehicle_number?: string | null;
  transporter_name?: string | null;
  delivery_note?: string | null;
  destination?: string | null;
  transaction_date: string;
  created_at: string;
  dispatched_by_name: string;
  delivery_reference?: string | null;
  remarks?: string | null;
  total_units: number;
  total_batches: number;
  is_cancelled?: boolean;
  cancelled_at?: string | null;
  cancelled_by_name?: string | null;
  cancel_reason?: string | null;
  batches: BillBatchSummary[];
}

export interface BillListItem {
  bill_number: string;
  shop_id: string;
  shop_name: string;
  shop_city: string;
  shop_gstin?: string | null;
  shop_address?: string | null;
  shop_state?: string | null;
  shop_phone?: string | null;
  vehicle_number?: string | null;
  transporter_name?: string | null;
  delivery_note?: string | null;
  destination?: string | null;
  transaction_date: string;
  created_at: string;
  dispatched_by_name: string;
  delivery_reference?: string | null;
  remarks?: string | null;
  total_units: number;
  total_batches: number;
  is_cancelled?: boolean;
  cancelled_at?: string | null;
  cancelled_by_name?: string | null;
  cancel_reason?: string | null;
  models_summary: string[];
}

export interface BillListResponse {
  items: BillListItem[];
  total: number;
  total_all: number;
  total_active: number;
  total_cancelled: number;
}

export interface CancelBillResponse {
  success: boolean;
  bill_number: string;
  message: string;
  cancelled_at: string;
  cancelled_by_name: string;
  returned_serials_count: number;
  ignored_serials_count: number;
  returned_serials: string[];
  ignored_serials: string[];
  restored_models: Array<{
    product_id: string;
    model: string;
    brand: string;
    restored_units: number;
    new_stock_qty: number;
  }>;
}

export interface UpdateOutwardLineResponse {
  success: boolean;
  message: string;
  line: BillLineItem;
  batch_id: string;
  matched_count: number;
  unmatched_count: number;
  flagged_count: number;
  product_id: string;
  current_stock_qty: number;
}

export interface DeleteOutwardLineResponse {
  success: boolean;
  message: string;
  deleted_serial: string;
  was_matched: boolean;
  action_taken: string;
  batch_id: string;
  batch_remaining_quantity: number;
  product_id: string;
  current_stock_qty: number;
}

export interface UpdateBillRequest {
  vehicle_number?: string;
  transporter_name?: string;
  delivery_note?: string;
  destination?: string;
  remarks?: string;
  transaction_date?: string;
}

export interface UpdateBillResponse {
  success: boolean;
  bill_number: string;
  message: string;
  vehicle_number?: string | null;
  transporter_name?: string | null;
  delivery_note?: string | null;
  destination?: string | null;
  remarks?: string | null;
  transaction_date?: string | null;
}

export interface DeleteBillResponse {
  success: boolean;
  bill_number: string;
  message: string;
  deleted_batches_count: number;
  deleted_lines_count: number;
  restored_serials_count: number;
}

export interface BulkSerialCheckItem {
  serial_number: string;
  exists: boolean;
  status?: string | null;
  status_label?: string | null;
  product_id?: string | null;
  product_name?: string | null;
  brand?: string | null;
  model?: string | null;
  shop_name?: string | null;
  unit_type?: string | null;
}

export interface BulkSerialCheckRequest {
  serials?: string[];
  serial_numbers?: string[];
}

export interface BulkSerialCheckResponse {
  total_checked?: number;
  existing_count: number;
  new_count: number;
  results?: BulkSerialCheckItem[];
  existing?: Record<string, BulkSerialCheckItem>;
}

export interface ExcelSerialImportItem {
  serial_number: string;
  product_id?: string | null;
  model_name?: string | null;
  unit_type?: string | null;
  row_index?: number | null;
  status?: string | null;
}

export interface ExcelSerialImportRequest {
  items: ExcelSerialImportItem[];
  default_product_id?: string | null;
  inward_reference?: string | null;
  batch_reference?: string | null;
  remarks?: string | null;
  skip_existing?: boolean;
  target_status?: string | null;
}

export interface ExcelSerialImportResponse {
  total_processed: number;
  imported_count: number;
  skipped_existing_count: number;
  skipped_invalid_count: number;
  skipped_serials: Array<{
    serial_number: string;
    reason: string;
    existing_status?: string | null;
    product_name?: string | null;
  }>;
  products_updated: Array<{
    product_id: string;
    product_name: string;
    model: string;
    added_count: number;
    new_stock: number;
  }>;
  inward_batch_ids: string[];
}

export interface ExcelSerialPreviewResponse {
  filename: string;
  sheet_names: string[];
  selected_sheet: string;
  columns: string[];
  suggested_serial_column?: string | null;
  suggested_model_column?: string | null;
  suggested_unit_type_column?: string | null;
  total_rows: number;
  sample_rows: Record<string, any>[];
}

export interface PrinterInfo {
  name: string;
  description?: string;
  comment?: string;
  is_default: boolean;
  status: string;
}

export interface PrintersResponse {
  printers: PrinterInfo[];
  default_printer?: string | null;
  server_time?: string;
  tailscale_ready?: boolean;
}

export interface GodownPrintReportRequest {
  report_type: string;
  printer_name?: string | null;
  category_id?: string | null;
  category_ids?: string[] | null;
  shop_id?: string | null;
  product_id?: string | null;
  product_ids?: string[] | null;
  date_from?: string | null;
  date_to?: string | null;
  inward_type?: string | null;
  is_matched?: boolean | null;
  available_only?: boolean;
  dry_run?: boolean;
}