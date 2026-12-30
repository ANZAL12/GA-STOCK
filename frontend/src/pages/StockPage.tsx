import React, { useEffect, useState, useRef, useMemo } from "react";
import * as XLSX from "xlsx";
import { apiRequest } from "../api/client";
import { apiCache } from "../api/cache";
import { useWebSocket } from "../api/useWebSocket";
import { useAuth } from "../context/AuthContext";
import type { Product, Category, PaginatedProductResponse, ProductSerialItem, ExcelSerialImportRequest, ExcelSerialImportResponse } from "../types";

import { Modal } from "../components/Modal";
import { 
  Search, 
  Layers, 
  Edit2, 
  Archive, 
  RotateCcw,
  AlertCircle,
  Trash2,
  Copy,
  Check,
  Barcode,
  X,
  Building2,
  Package,
  FileSpreadsheet,
  Upload,
  UploadCloud,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  GitMerge
} from "lucide-react";

export const StockPage: React.FC = () => {
  const { isAdmin } = useAuth();
  const pageSize = 48;
  const initialCacheKey = `/products/paginated?is_active=true&limit=${pageSize}&offset=0`;
  const initialCachedPage = apiCache.get<PaginatedProductResponse>(initialCacheKey);

  const [products, setProducts] = useState<Product[]>(() => initialCachedPage?.items || []);
  const [categories, setCategories] = useState<Category[]>(() => apiCache.get<Category[]>("/categories") || []);
  const [existingBrands, setExistingBrands] = useState<string[]>(() => apiCache.get<string[]>("/products/brands") || []);
  const [selectedCategory, setSelectedCategory] = useState<string>("all");
  const [showEmptyCategories] = useState<boolean>(() => {
    return localStorage.getItem("feature_show_empty_categories") === "true";
  });
  const [search, setSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [filterStatus, setFilterStatus] = useState<"active" | "deactivated">("active");
  const [currentPage, setCurrentPage] = useState<number>(1);
  const [jumpPageInput, setJumpPageInput] = useState<string>("");
  const [totalCounts, setTotalCounts] = useState(() => ({
    total: initialCachedPage?.total ?? 0,
    active: initialCachedPage?.active_count ?? 0,
    deactivated: initialCachedPage?.deactivated_count ?? 0,
  }));
  const [loading, setLoading] = useState(() => !initialCachedPage || !apiCache.hasValid("/categories"));
  const [pullingTally, setPullingTally] = useState(false);
  const [tallyNotice, setTallyNotice] = useState<string | null>(null);
  const [tallyError, setTallyError] = useState<string | null>(null);
  const fetchSeqRef = useRef(0);
  const gridTopRef = useRef<HTMLDivElement | null>(null);
  const isPageChangingRef = useRef(false);

  // Modal state
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [editingProduct, setEditingProduct] = useState<Product | null>(null);
  const [formData, setFormData] = useState({
    name: "",
    sku: "",
    category_id: "",
    brand: "",
    model: "",
    size_capacity: "",
    unit: "piece",
    opening_stock_qty: 0,
    description: "",
    is_active: true,
    has_dual_serial: false,
    serial_number_required: true,
  });
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  // Combine / Merge with another model state (in Edit Modal)
  const [showMergeSection, setShowMergeSection] = useState(false);
  const [mergeSearch, setMergeSearch] = useState("");
  const [mergeCandidates, setMergeCandidates] = useState<Product[]>([]);
  const [mergeSearching, setMergeSearching] = useState(false);
  const [mergeTarget, setMergeTarget] = useState<Product | null>(null);
  const [merging, setMerging] = useState(false);

  // Bulk / Parcel Modal state
  const [modalMode, setModalMode] = useState<"single" | "bulk">("single");
  const [bulkCategory, setBulkCategory] = useState<string>("");
  const [bulkBrand, setBulkBrand] = useState<string>("");
  const [bulkText, setBulkText] = useState<string>("");
  const [bulkOpeningQty, setBulkOpeningQty] = useState<number>(0);
  const [bulkDescription, setBulkDescription] = useState<string>("");
  const [bulkResult, setBulkResult] = useState<{
    created_count: number;
    skipped_count: number;
    skipped_models: string[];
  } | null>(null);

  // Compute parsed unique model numbers from bulkText
  const parsedBulkModels = React.useMemo(() => {
    if (!bulkText.trim()) return [];
    const lines = bulkText
      .split(/[\n,;]+/)
      .map((s) => s.trim())
      .filter((s) => s.length > 0);
    return Array.from(new Set(lines));
  }, [bulkText]);

  // Parsed bulk model numbers come from bulkText; existingBrands comes from /products/brands

  // Excel File Parser state
  const [excelFileName, setExcelFileName] = useState<string | null>(null);
  const [excelWorkbook, setExcelWorkbook] = useState<XLSX.WorkBook | null>(null);
  const [excelSheets, setExcelSheets] = useState<string[]>([]);
  const [excelSelectedSheet, setExcelSelectedSheet] = useState<string>("");
  const [excelColumns, setExcelColumns] = useState<string[]>([]);
  const [excelSelectedColumn, setExcelSelectedColumn] = useState<string>("");
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const parseSheetData = (wb: XLSX.WorkBook, sheetName: string, targetColName?: string) => {
    const worksheet = wb.Sheets[sheetName];
    if (!worksheet) return;

    const rows = XLSX.utils.sheet_to_json<any[]>(worksheet, { header: 1, defval: "" });
    if (!rows || rows.length === 0) {
      setFormError("The selected Excel sheet appears to be empty.");
      return;
    }

    // Determine header row from the first row that has non-empty values
    let headerRowIdx = 0;
    for (let i = 0; i < Math.min(6, rows.length); i++) {
      if (rows[i] && rows[i].some((cell: any) => String(cell || "").trim().length > 0)) {
        headerRowIdx = i;
        break;
      }
    }

    const headerRow = rows[headerRowIdx] || [];
    const colNames: string[] = headerRow.map((cell: any, idx: number) => {
      const str = String(cell || "").trim();
      return str || `Column ${idx + 1}`;
    });

    setExcelColumns(colNames);

    // Auto-detect model column if not explicitly given
    let colIdx = 0;
    if (targetColName && colNames.includes(targetColName)) {
      colIdx = colNames.indexOf(targetColName);
    } else {
      const keywords = ["model", "model no", "model number", "model code", "item model", "product model", "code", "item code", "item", "description"];
      const match = colNames.findIndex((c) =>
        keywords.some((kw) => c.toLowerCase().includes(kw))
      );
      if (match !== -1) {
        colIdx = match;
      }
    }

    const chosenCol = colNames[colIdx] || colNames[0];
    setExcelSelectedColumn(chosenCol);

    // Extract values from that column starting after the header row
    const extracted: string[] = [];
    for (let r = headerRowIdx + 1; r < rows.length; r++) {
      const val = rows[r]?.[colIdx];
      if (val !== undefined && val !== null) {
        const strVal = String(val).trim();
        if (
          strVal &&
          !strVal.toLowerCase().startsWith("model") &&
          !strVal.toLowerCase().startsWith("total")
        ) {
          extracted.push(strVal);
        }
      }
    }

    const uniqueExtracted = Array.from(new Set(extracted));
    setBulkText(uniqueExtracted.join("\n"));
    setFormError(null);
  };

  const handleExcelFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    setExcelFileName(file.name);
    const reader = new FileReader();
    reader.onload = (evt) => {
      try {
        const buffer = evt.target?.result as ArrayBuffer;
        const wb = XLSX.read(buffer, { type: "array" });
        const sheets = wb.SheetNames;
        if (!sheets || sheets.length === 0) {
          setFormError("No sheets found in Excel file.");
          return;
        }
        setExcelWorkbook(wb);
        setExcelSheets(sheets);
        setExcelSelectedSheet(sheets[0]);
        parseSheetData(wb, sheets[0]);
      } catch (err: any) {
        setFormError("Failed to parse Excel file: " + (err.message || String(err)));
      }
    };
    reader.readAsArrayBuffer(file);
    if (e.target) e.target.value = "";
  };

  // Serial Numbers Modal state
  const [isSerialModalOpen, setIsSerialModalOpen] = useState(false);
  const [selectedProductForSerials, setSelectedProductForSerials] = useState<Product | null>(null);
  const [productSerials, setProductSerials] = useState<ProductSerialItem[]>([]);
  const [serialsLoading, setSerialsLoading] = useState(false);
  const [serialSearch, setSerialSearch] = useState("");
  const [serialStatusFilter, setSerialStatusFilter] = useState<"all" | "available" | "dispatched" | "other">("all");
  const [deletingSerialId, setDeletingSerialId] = useState<string | null>(null);
  const [serialActionMsg, setSerialActionMsg] = useState<{ type: "success" | "error"; text: string } | null>(null);
  const [copiedSerial, setCopiedSerial] = useState<string | null>(null);
  const [copiedModelId, setCopiedModelId] = useState<string | null>(null);
  const [serialCurrentPage, setSerialCurrentPage] = useState(1);
  const SERIALS_PER_PAGE = 50;

  const openSerialModal = async (p: Product) => {
    setSelectedProductForSerials(p);
    setIsSerialModalOpen(true);
    setSerialsLoading(true);
    setSerialSearch("");
    setSerialStatusFilter("all");
    setSerialCurrentPage(1);
    setSerialActionMsg(null);
    try {
      const list = await apiRequest<ProductSerialItem[]>(`/products/${p.id}/serials`, { cache: false });
      setProductSerials(list);
    } catch (err: any) {
      console.error("Failed to load serials", err);
      setSerialActionMsg({ type: "error", text: err.message || "Failed to load scanned serials" });
    } finally {
      setSerialsLoading(false);
    }
  };

  const handleDeleteSerial = async (item: ProductSerialItem) => {
    if (!selectedProductForSerials) return;
    const confirmPrompt = `Are you sure you want to delete serial number "${item.serial_number}"?\n\nThis will remove the scanned record and adjust stock count.`;
    if (!window.confirm(confirmPrompt)) return;

    setDeletingSerialId(item.id);
    setSerialActionMsg(null);

    try {
      const res = await apiRequest<{
        success: boolean;
        message: string;
        product_id: string;
        current_stock_qty: number;
      }>(`/serials/${encodeURIComponent(item.id)}`, {
        method: "DELETE",
      });

      // Remove from serials list
      setProductSerials((prev) => prev.filter((s) => s.id !== item.id));

      // Refresh product to sync current_stock_qty and dispatched_qty in modal and card
      try {
        const refreshed = await apiRequest<Product>(`/products/${selectedProductForSerials.id}`);
        setSelectedProductForSerials(refreshed);
        setProducts((prev) =>
          prev.map((p) => (p.id === refreshed.id ? refreshed : p))
        );
      } catch {
        setSelectedProductForSerials((prev) =>
          prev ? { ...prev, current_stock_qty: res.current_stock_qty } : null
        );
        setProducts((prev) =>
          prev.map((p) =>
            p.id === selectedProductForSerials.id ? { ...p, current_stock_qty: res.current_stock_qty } : p
          )
        );
      }

      setSerialActionMsg({ type: "success", text: `Serial "${item.serial_number}" deleted successfully.` });
      setTimeout(() => setSerialActionMsg(null), 4000);
    } catch (err: any) {
      setSerialActionMsg({ type: "error", text: err.message || "Failed to delete serial" });
    } finally {
      setDeletingSerialId(null);
    }
  };

  const copyTextToClipboard = async (text: string) => {
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch {
        // Fallback below for non-HTTPS contexts
      }
    }
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    document.execCommand("copy");
    document.body.removeChild(textarea);
  };

  const handleCopySerial = (serial: string) => {
    void copyTextToClipboard(serial);
    setCopiedSerial(serial);
    setTimeout(() => setCopiedSerial(null), 2000);
  };

  const handleCopyModel = (e: React.MouseEvent, productId: string, modelText: string) => {
    e.stopPropagation();
    void copyTextToClipboard(modelText);
    setCopiedModelId(productId);
    setTimeout(() => setCopiedModelId((prev) => (prev === productId ? null : prev)), 2000);
  };

  // Setting for Serial Import
  const [isImportEnabled, setIsImportEnabled] = useState(false);

  useEffect(() => {
    setIsImportEnabled(localStorage.getItem("feature_activate_serial_import") === "true");
  }, []);

  // Dedicated Model Serial Import Modal State
  const [isImportModalOpen, setIsImportModalOpen] = useState(false);
  const [importProduct, setImportProduct] = useState<Product | null>(null);
  const [importTargetStatus, setImportTargetStatus] = useState<"available" | "dispatched" | "returned" | "damaged" | "under_repair" | "lost">("available");
  const [importUnitType, setImportUnitType] = useState<"auto" | "indoor" | "outdoor">("auto");
  const [importSerialsText, setImportSerialsText] = useState("");
  const [importBatchRef, setImportBatchRef] = useState("");
  const [importSkipExisting, setImportSkipExisting] = useState(true);
  const [importSubmitting, setImportSubmitting] = useState(false);
  const [importModalError, setImportModalError] = useState<string | null>(null);
  const [importSuccessResult, setImportSuccessResult] = useState<{
    imported_count: number;
    skipped_existing_count: number;
    skipped_invalid_count: number;
    new_stock: number;
    message: string;
  } | null>(null);
  const importFileInputRef = useRef<HTMLInputElement | null>(null);

  const openImportModal = (p: Product) => {
    setImportProduct(p);
    setImportTargetStatus("available");
    setImportUnitType("auto");
    setImportSerialsText("");
    setImportBatchRef(`IMPORT_${p.model.replace(/\s+/g, "_").toUpperCase()}`);
    setImportSkipExisting(true);
    setImportModalError(null);
    setImportSuccessResult(null);
    setIsImportModalOpen(true);
  };

  const parsedImportSerials = React.useMemo(() => {
    if (!importSerialsText.trim()) return [];
    return Array.from(
      new Set(
        importSerialsText
          .split(/[\n,;]+/)
          .map((s) => s.trim().toUpperCase())
          .filter((s) => s.length > 0)
      )
    );
  }, [importSerialsText]);

  const handleImportFileUpload = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    const reader = new FileReader();
    reader.onload = (evt) => {
      try {
        const data = evt.target?.result;
        const wb = XLSX.read(data, { type: "binary" });
        const firstSheetName = wb.SheetNames[0];
        const worksheet = wb.Sheets[firstSheetName];
        const rows = XLSX.utils.sheet_to_json<any[]>(worksheet, { header: 1, defval: "" });

        const extractedSerials: string[] = [];
        for (const row of rows) {
          if (!row || !Array.isArray(row)) continue;
          for (const cell of row) {
            const val = String(cell || "").trim();
            if (val.length >= 3 && !/^(serial|sl|no|model|brand|date|qty|remarks)$/i.test(val)) {
              extractedSerials.push(val.toUpperCase());
            }
          }
        }

        const uniqueExtracted = Array.from(new Set(extractedSerials));
        if (uniqueExtracted.length > 0) {
          setImportSerialsText((prev) => {
            const combined = prev.trim() ? `${prev.trim()}\n${uniqueExtracted.join("\n")}` : uniqueExtracted.join("\n");
            return combined;
          });
          setImportModalError(null);
        } else {
          setImportModalError("No valid serial numbers found in the uploaded file.");
        }
      } catch (err: any) {
        setImportModalError(`Could not read file: ${err.message || "Invalid file format"}`);
      }
    };
    reader.readAsBinaryString(file);
    e.target.value = "";
  };

  const handleExecuteImport = async () => {
    if (!importProduct) return;
    if (parsedImportSerials.length === 0) {
      setImportModalError("Please enter or upload at least one valid serial number.");
      return;
    }

    setImportSubmitting(true);
    setImportModalError(null);
    setImportSuccessResult(null);

    try {
      const items = parsedImportSerials.map((sn) => ({
        serial_number: sn,
        product_id: importProduct.id,
        unit_type: importUnitType === "auto" ? null : importUnitType,
        status: importTargetStatus,
      }));

      const payload: ExcelSerialImportRequest = {
        items,
        default_product_id: importProduct.id,
        batch_reference: importBatchRef.trim() || `IMPORT_${importTargetStatus.toUpperCase()}`,
        inward_reference: importBatchRef.trim() || `IMPORT_${importTargetStatus.toUpperCase()}`,
        target_status: importTargetStatus,
        skip_existing: importSkipExisting,
        remarks: `Model Import: ${importProduct.brand} ${importProduct.model} as ${importTargetStatus.toUpperCase()}`,
      };

      const res = await apiRequest<ExcelSerialImportResponse>("/serials/import-bulk", {
        method: "POST",
        body: JSON.stringify(payload),
      });

      const updatedStock = res.products_updated?.[0]?.new_stock ?? importProduct.current_stock_qty;

      setImportSuccessResult({
        imported_count: res.imported_count,
        skipped_existing_count: res.skipped_existing_count,
        skipped_invalid_count: res.skipped_invalid_count,
        new_stock: updatedStock,
        message: res.imported_count > 0 
          ? `Successfully recorded ${res.imported_count} serials as ${importTargetStatus.toUpperCase()}!`
          : `No new serials imported. ${res.skipped_existing_count} were already present in database.`,
      });

      // Refresh product list and stock count
      await fetchStock();

      // If serials modal is open for this product, refresh its serials
      if (selectedProductForSerials?.id === importProduct.id) {
        const refreshedList = await apiRequest<ProductSerialItem[]>(`/products/${importProduct.id}/serials`);
        setProductSerials(refreshedList);
        setSelectedProductForSerials((prev) =>
          prev ? { ...prev, current_stock_qty: updatedStock } : null
        );
      }
    } catch (err: any) {
      setImportModalError(err.message || "Failed to import serials.");
    } finally {
      setImportSubmitting(false);
    }
  };

  const fetchMeta = async (force = false) => {
    try {
      const [cats, brands] = await Promise.all([
        apiRequest<Category[]>("/categories", { forceRefresh: force }),
        apiRequest<string[]>("/products/brands", { forceRefresh: force }).catch(() => [] as string[]),
      ]);
      setCategories(cats);
      if (brands.length > 0) {
        setExistingBrands(brands);
      }
    } catch (e) {
      console.error(e);
    }
  };

  const fetchProductsPage = async (
    page = currentPage,
    status = filterStatus,
    query = debouncedSearch,
    catId = selectedCategory,
    force = false
  ) => {
    const seq = ++fetchSeqRef.current;
    const params = new URLSearchParams();
    const activeFlag = isAdmin ? status === "active" : true;
    params.append("is_active", String(activeFlag));
    if (catId && catId !== "all") params.append("category_id", catId);
    if (query.trim()) params.append("q", query.trim());
    params.append("limit", String(pageSize));
    params.append("offset", String((page - 1) * pageSize));

    const endpoint = `/products/paginated?${params.toString()}`;
    const hasCached = !force && apiCache.hasValid(endpoint);
    if (!hasCached) {
      setLoading(true);
    }

    try {
      const res = await apiRequest<PaginatedProductResponse>(endpoint, { forceRefresh: force });
      if (seq !== fetchSeqRef.current) return;

      const nextTotal = res.total || 0;
      const nextTotalPages = Math.max(1, Math.ceil(nextTotal / pageSize));
      if (page > nextTotalPages) {
        setCurrentPage(nextTotalPages);
        return;
      }

      setProducts(res.items || []);
      setTotalCounts({
        total: nextTotal,
        active: res.active_count ?? 0,
        deactivated: res.deactivated_count ?? 0,
      });
    } catch (e) {
      if (seq === fetchSeqRef.current) {
        console.error(e);
      }
    } finally {
      if (seq === fetchSeqRef.current) {
        setLoading(false);
      }
    }
  };

  const fetchStock = async (force = false) => {
    await Promise.all([
      fetchMeta(force),
      fetchProductsPage(currentPage, filterStatus, debouncedSearch, selectedCategory, force),
    ]);
  };

  const latestFetchRef = useRef<(force?: boolean) => Promise<void>>(fetchStock);
  latestFetchRef.current = fetchStock;

  const handlePullTallyMasters = async () => {
    setPullingTally(true);
    setTallyError(null);
    try {
      const res = await apiRequest<{ status: string; message: string }>("/tally/sync-masters", {
        method: "POST",
      });
      await fetchStock(true);
      setTallyNotice(res.message || "Pulled items and categories from Tally.");
      setTimeout(() => setTallyNotice(null), 5000);
    } catch (err) {
      setTallyError(err instanceof Error ? err.message : "Failed to pull items from Tally.");
    } finally {
      setPullingTally(false);
    }
  };

  useEffect(() => {
    fetchMeta();
  }, []);

  // Debounce search input (250ms) and reset to page 1 when search changes
  useEffect(() => {
    if (search === debouncedSearch) return;
    const handler = setTimeout(() => {
      setDebouncedSearch(search);
      setCurrentPage(1);
    }, 250);
    return () => clearTimeout(handler);
  }, [search, debouncedSearch]);

  useEffect(() => {
    fetchProductsPage(currentPage, filterStatus, debouncedSearch, selectedCategory);
  }, [currentPage, filterStatus, debouncedSearch, selectedCategory, isAdmin]);

  // Smooth scroll back to top of grid after page change
  useEffect(() => {
    if (isPageChangingRef.current) {
      isPageChangingRef.current = false;
      requestAnimationFrame(() => {
        gridTopRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    }
  }, [products]);

  useWebSocket((event, data) => {
    if (
      event === "product_created" ||
      event === "product_updated" ||
      event === "product_deleted" ||
      event === "category_created" ||
      event === "category_updated" ||
      event === "category_deleted" ||
      event === "stock_updated"
    ) {
      if (event === "product_deleted" && data && data.id) {
        setProducts((prev) => prev.filter((p) => p.id !== data.id));
      } else if (event === "product_updated" && data && data.id) {
        setProducts((prev) => prev.map((p) => (p.id === data.id ? { ...p, ...(data as Product) } : p)));
      }
      apiCache.invalidate("/products");
      apiCache.invalidate("/categories");
      void latestFetchRef.current(true);
    }
  });

  const openEditModal = (p: Product) => {
    setEditingProduct(p);
    setModalMode("single");
    setFormData({
      name: p.name,
      sku: p.sku || "",
      category_id: p.category_id,
      brand: p.brand,
      model: p.model,
      size_capacity: p.size_capacity || "",
      unit: p.unit,
      opening_stock_qty: p.opening_stock_qty,
      description: p.description || "",
      is_active: p.is_active,
      has_dual_serial: Boolean(p.has_dual_serial),
      serial_number_required: p.serial_number_required ?? true,
    });
    setFormError(null);
    setShowMergeSection(false);
    setMergeSearch(p.model);
    setMergeCandidates([]);
    setMergeTarget(null);
    setIsModalOpen(true);
  };

  useEffect(() => {
    if (!isModalOpen || !editingProduct || !showMergeSection) return;
    let cancelled = false;
    const timer = setTimeout(async () => {
      setMergeSearching(true);
      try {
        const params = new URLSearchParams();
        if (mergeSearch.trim()) params.append("q", mergeSearch.trim());
        params.append("limit", "25");
        params.append("offset", "0");
        const res = await apiRequest<PaginatedProductResponse>(
          `/products/paginated?${params.toString()}`,
          { cache: false }
        );
        if (!cancelled) {
          setMergeCandidates((res.items || []).filter((item) => item.id !== editingProduct.id));
        }
      } catch {
        if (!cancelled) setMergeCandidates([]);
      } finally {
        if (!cancelled) setMergeSearching(false);
      }
    }, 200);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [isModalOpen, editingProduct, showMergeSection, mergeSearch]);

  const formatProductLabel = (p: Product) => {
    const model = (p.model || "").trim();
    const brand = (p.brand || "").trim();
    if (!brand) return model || p.name;
    return model.toLowerCase().startsWith(brand.toLowerCase()) ? model : `${brand} ${model}`;
  };

  const handleMergeProduct = async () => {
    if (!editingProduct || !mergeTarget) return;
    const fromLabel = formatProductLabel(editingProduct);
    const toLabel = formatProductLabel(mergeTarget);
    const fromCat = editingProduct.category_name || "Category";
    const toCat = mergeTarget.category_name || "Category";
    const confirmMsg =
      `MOVE DATA TO SELECTED MODEL?\n\n` +
      `From (will be removed): ${fromLabel} [${fromCat}]\n` +
      `Into (will keep all data): ${toLabel} [${toCat}]\n\n` +
      `All scanned serials, inward/outward batches, returns, Tally bill links, and stock quantities will move into "${toLabel} [${toCat}]".`;
    if (!window.confirm(confirmMsg)) return;

    setMerging(true);
    setFormError(null);
    try {
      const sourceId = editingProduct.id;
      const sourceWasActive = editingProduct.is_active;
      const updatedTarget = await apiRequest<Product>(`/products/${sourceId}/merge`, {
        method: "POST",
        body: JSON.stringify({ target_product_id: mergeTarget.id }),
      });

      // Instantly reflect removal of source and updated stock/counts on target in UI
      setProducts((prev) =>
        prev
          .filter((p) => p.id !== sourceId)
          .map((p) => (p.id === updatedTarget.id ? updatedTarget : p))
      );
      setTotalCounts((prev) => ({
        total: Math.max(0, prev.total - 1),
        active: sourceWasActive ? Math.max(0, prev.active - 1) : prev.active,
        deactivated: !sourceWasActive ? Math.max(0, prev.deactivated - 1) : prev.deactivated,
      }));
      setIsModalOpen(false);
      setEditingProduct(null);
      setMergeTarget(null);
      setTallyNotice(`Moved data from "${fromLabel} [${fromCat}]" into "${toLabel} [${toCat}]".`);
      setTimeout(() => setTallyNotice(null), 5000);
      void fetchStock(true);
    } catch (err: any) {
      setFormError(err.message || "Failed to move model data.");
    } finally {
      setMerging(false);
    }
  };

  const handleBulkSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!bulkCategory) {
      setFormError("Please select a category.");
      return;
    }
    if (!bulkBrand.trim()) {
      setFormError("Please enter a brand name.");
      return;
    }
    if (parsedBulkModels.length === 0) {
      setFormError("Please paste or write at least one model number.");
      return;
    }

    setSubmitting(true);
    setFormError(null);
    setBulkResult(null);

    try {
      const res = await apiRequest<{
        created_count: number;
        skipped_count: number;
        created: Product[];
        skipped_models: string[];
      }>("/products/bulk", {
        method: "POST",
        body: JSON.stringify({
          category_id: bulkCategory,
          brand: bulkBrand.trim(),
          models: parsedBulkModels,
          opening_stock_qty: Number(bulkOpeningQty) || 0,
          description: bulkDescription.trim() || null,
        }),
      });

      setBulkResult({
        created_count: res.created_count,
        skipped_count: res.skipped_count,
        skipped_models: res.skipped_models || [],
      });

      if (res.created && res.created.length > 0) {
        setProducts((prev) => [
          ...res.created,
          ...prev.filter((p) => !res.created.some((c) => c.id === p.id)),
        ]);
        if (selectedCategory !== "all" && selectedCategory !== bulkCategory) {
          setSelectedCategory("all");
        }
      }

      await fetchStock();

      if (res.skipped_count === 0) {
        setIsModalOpen(false);
      }
    } catch (err: any) {
      setFormError(err.message || "Failed to bulk add models.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setFormError(null);

    const finalName = `${formData.brand.trim()} ${formData.model.trim()}`.trim();

    if (
      isAdmin &&
      editingProduct &&
      editingProduct.has_had_inward &&
      Number(formData.opening_stock_qty) !== editingProduct.opening_stock_qty
    ) {
      const oldQty = editingProduct.opening_stock_qty;
      const newQty = Number(formData.opening_stock_qty) || 0;
      const diff = newQty - oldQty;
      const diffStr = diff > 0 ? `+${diff}` : `${diff}`;
      const confirmMsg =
        `⚠️ CONFIRM STOCK ADJUSTMENT\n\n` +
        `Scanning has already started for "${editingProduct.brand} ${editingProduct.model}".\n\n` +
        `• Old Opening Stock: ${oldQty}\n` +
        `• New Opening Stock: ${newQty}\n` +
        `• Live Stock Adjustment: ${diffStr} unit(s)\n\n` +
        `Are you sure you want to proceed with this stock adjustment?`;

      if (!window.confirm(confirmMsg)) {
        setSubmitting(false);
        return;
      }
    }

    try {
      if (editingProduct) {
        const updated = await apiRequest<Product>(`/products/${editingProduct.id}`, {
          method: "PUT",
          body: JSON.stringify({
            name: finalName,
            sku: null,
            category_id: formData.category_id,
            brand: formData.brand.trim(),
            model: formData.model.trim(),
            size_capacity: null,
            unit: "piece",
            description: formData.description?.trim() || null,
            opening_stock_qty: Number(formData.opening_stock_qty) || 0,
            is_active: formData.is_active,
            has_dual_serial: formData.has_dual_serial,
            serial_number_required: formData.serial_number_required,
          }),
        });
        setProducts((prev) => prev.map((p) => (p.id === updated.id ? updated : p)));
      } else {
        const created = await apiRequest<Product>("/products", {
          method: "POST",
          body: JSON.stringify({
            name: finalName,
            category_id: formData.category_id,
            brand: formData.brand.trim(),
            model: formData.model.trim(),
            sku: null,
            size_capacity: null,
            unit: "piece",
            description: formData.description?.trim() || null,
            opening_stock_qty: Number(formData.opening_stock_qty) || 0,
            has_dual_serial: formData.has_dual_serial,
            serial_number_required: formData.serial_number_required,
          }),
        });
        // Instantly display the newly added product on screen!
        setProducts((prev) => [created, ...prev.filter((p) => p.id !== created.id)]);
        // Switch to "all" if current category filter would hide the new product
        if (selectedCategory !== "all" && selectedCategory !== created.category_id) {
          setSelectedCategory("all");
        }
      }
      setIsModalOpen(false);
      await fetchStock(true);
    } catch (err: any) {
      setFormError(err.message || "Failed to save product.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleDeactivate = async (id: string, name: string) => {
    if (!window.confirm(`Deactivate '${name}'? Deactivated models are hidden from staff scanning but remain in admin for tracking.`)) {
      return;
    }
    try {
      await apiRequest(`/products/${id}`, { method: "DELETE" });
      setProducts((prev) => prev.map((p) => (p.id === id ? { ...p, is_active: false } : p)));
      await fetchStock();
    } catch (e: any) {
      alert(e.message || "Failed to deactivate");
    }
  };

  const handleReactivate = async (id: string, name: string) => {
    if (!window.confirm(`Reactivate '${name}'? This will make the model active and available for inward/outward scanning.`)) {
      return;
    }
    try {
      await apiRequest(`/products/${id}/reactivate`, { method: "POST" });
      setProducts((prev) => prev.map((p) => (p.id === id ? { ...p, is_active: true } : p)));
      await fetchStock();
    } catch (e: any) {
      alert(e.message || "Failed to reactivate");
    }
  };

  const activeCount = totalCounts.active;
  const deactivatedCount = totalCounts.deactivated;
  const totalPages = Math.max(1, Math.ceil(totalCounts.total / pageSize));

  const handlePageChange = (newPage: number) => {
    const target = Math.max(1, Math.min(newPage, totalPages));
    if (target !== currentPage) {
      isPageChangingRef.current = true;
      setCurrentPage(target);
      setJumpPageInput("");
    }
  };

  const handleJumpSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const p = parseInt(jumpPageInput, 10);
    if (!isNaN(p) && p >= 1 && p <= totalPages) {
      handlePageChange(p);
    }
  };

  const getProductPageNumbers = () => {
    const pages: (number | string)[] = [];
    if (totalPages <= 7) {
      for (let i = 1; i <= totalPages; i++) pages.push(i);
    } else {
      if (currentPage <= 4) {
        pages.push(1, 2, 3, 4, 5, "...", totalPages);
      } else if (currentPage >= totalPages - 3) {
        pages.push(1, "...", totalPages - 4, totalPages - 3, totalPages - 2, totalPages - 1, totalPages);
      } else {
        pages.push(1, "...", currentPage - 1, currentPage, currentPage + 1, "...", totalPages);
      }
    }
    return pages;
  };

  const normalizeAlphaNum = (val: string | null | undefined): string => {
    if (!val) return "";
    return val.toLowerCase().replace(/[^a-z0-9]/g, "");
  };

  const filteredProductSerials = useMemo(() => {
    const rawQuery = serialSearch.trim();
    const tokens = rawQuery ? rawQuery.toLowerCase().split(/\s+/).filter(Boolean) : [];
    const normalizedQuery = normalizeAlphaNum(rawQuery);

    return productSerials.filter((s) => {
      let matchesSearch = true;
      if (tokens.length > 0) {
        const fullSerialText = [
          s.serial_number || "",
          s.shop_name || "",
          s.shop_city || "",
          s.inward_ref || "",
          s.inward_type || "",
          s.delivery_ref || "",
          s.unit_type || "",
          s.status || "",
          s.status_label || "",
        ].join(" ").toLowerCase();

        const normSerialText = normalizeAlphaNum(fullSerialText);

        const allTokensMatch = tokens.every((token) => fullSerialText.includes(token));
        const normMatch = normalizedQuery ? normSerialText.includes(normalizedQuery) : false;

        matchesSearch = allTokensMatch || normMatch;
      }

      if (!matchesSearch) return false;

      if (serialStatusFilter === "all") return true;
      if (serialStatusFilter === "available") return s.status === "available";
      if (serialStatusFilter === "dispatched") return s.status === "dispatched";
      if (serialStatusFilter === "other") return s.status !== "available" && s.status !== "dispatched";
      return true;
    });
  }, [productSerials, serialSearch, serialStatusFilter]);

  const totalSerialPages = Math.ceil(filteredProductSerials.length / SERIALS_PER_PAGE) || 1;
  const safeSerialPage = Math.min(Math.max(serialCurrentPage, 1), totalSerialPages);
  const paginatedProductSerials = filteredProductSerials.slice(
    (safeSerialPage - 1) * SERIALS_PER_PAGE,
    safeSerialPage * SERIALS_PER_PAGE
  );

  const getSerialPageNumbers = () => {
    const pages: (number | string)[] = [];
    if (totalSerialPages <= 5) {
      for (let i = 1; i <= totalSerialPages; i++) pages.push(i);
    } else {
      if (safeSerialPage <= 3) {
        pages.push(1, 2, 3, "...", totalSerialPages);
      } else if (safeSerialPage >= totalSerialPages - 2) {
        pages.push(1, "...", totalSerialPages - 2, totalSerialPages - 1, totalSerialPages);
      } else {
        pages.push(1, "...", safeSerialPage, "...", totalSerialPages);
      }
    }
    return pages;
  };

  return (
    <div className="space-y-6 animate-fade-in pb-12">
      
      {/* Title & Actions Bar */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">
            Stock Inventory
          </h1>
          <p className="text-xs text-slate-500 font-medium mt-0.5">
            Real-time stock counts by model • Pre-go-live and tracked serials
          </p>
        </div>

        {isAdmin && (
          <button
            type="button"
            onClick={handlePullTallyMasters}
            disabled={pullingTally}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-white text-slate-700 border border-slate-200 text-xs font-semibold hover:bg-slate-50 shadow-xs transition-all cursor-pointer self-start sm:self-auto disabled:opacity-50"
            title="Pull stock groups (categories), stock items, and quantities from Tally"
          >
            <RotateCcw size={14} className={pullingTally ? "animate-spin text-[#3C3489]" : "text-[#3C3489]"} />
            <span>{pullingTally ? "Pulling from Tally..." : "Pull Tally Items"}</span>
          </button>
        )}
      </div>

      {tallyNotice && (
        <div className="bg-emerald-50 border border-emerald-200 text-emerald-800 px-4 py-3 rounded-xl text-xs font-semibold flex items-center justify-between gap-2">
          <span className="flex items-center gap-2">
            <CheckCircle2 size={16} className="text-emerald-600 shrink-0" />
            {tallyNotice}
          </span>
          <button type="button" onClick={() => setTallyNotice(null)} className="text-emerald-600 hover:text-emerald-800">
            <X size={14} />
          </button>
        </div>
      )}

      {tallyError && (
        <div className="bg-rose-50 border border-rose-200 text-rose-800 px-4 py-3 rounded-xl text-xs font-semibold flex items-center justify-between gap-2">
          <span className="flex items-center gap-2">
            <AlertCircle size={16} className="text-rose-600 shrink-0" />
            {tallyError}
          </span>
          <button type="button" onClick={() => setTallyError(null)} className="text-rose-600 hover:text-rose-800">
            <X size={14} />
          </button>
        </div>
      )}

      {/* Filter Tabs & Search */}
      <div className="space-y-3">
        <div className="flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-3">
          {/* Status Pills for Admin */}
          {isAdmin ? (
            <div className="flex items-center gap-1 p-1 bg-slate-100 rounded-xl w-fit text-xs font-medium">
              <button
                type="button"
                onClick={() => {
                  setFilterStatus("active");
                  setCurrentPage(1);
                }}
                className={`px-3 py-1.5 rounded-lg transition-all cursor-pointer flex items-center gap-1.5 ${
                  filterStatus === "active"
                    ? "bg-white text-emerald-700 font-semibold shadow-xs"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                <span className="w-2 h-2 rounded-full bg-emerald-500 inline-block" />
                Active Models ({activeCount})
              </button>
              <button
                type="button"
                onClick={() => {
                  setFilterStatus("deactivated");
                  setCurrentPage(1);
                }}
                className={`px-3 py-1.5 rounded-lg transition-all cursor-pointer flex items-center gap-1.5 ${
                  filterStatus === "deactivated"
                    ? "bg-white text-amber-800 font-semibold shadow-xs"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                <span className={`w-2 h-2 rounded-full ${deactivatedCount > 0 ? "bg-amber-500" : "bg-slate-400"} inline-block`} />
                Deactivated ({deactivatedCount})
              </button>
            </div>
          ) : (
            <div />
          )}

          <div className="relative w-full sm:w-72 shrink-0">
            <Search size={15} className="absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-400" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Filter models, brand, category, SKU..."
              className="w-full pl-9 pr-8 py-2 text-xs rounded-xl border border-slate-200 bg-white focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489] transition-all text-slate-800 placeholder-slate-400"
            />
            {search && (
              <button
                type="button"
                onClick={() => {
                  setSearch("");
                  setDebouncedSearch("");
                  setCurrentPage(1);
                }}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 p-0.5 rounded cursor-pointer"
                title="Clear search"
              >
                <X size={14} />
              </button>
            )}
          </div>
        </div>

        {/* Category Pills */}
        <div className="flex items-center gap-1.5 overflow-x-auto pb-1 max-w-full">
          <button
            onClick={() => {
              setSelectedCategory("all");
              setSearch("");
              setDebouncedSearch("");
              setCurrentPage(1);
            }}
            className={`px-3.5 py-1.5 rounded-full text-xs font-medium whitespace-nowrap transition-colors cursor-pointer ${
              selectedCategory === "all"
                ? "bg-[#3C3489] text-white shadow-sm"
                : "bg-white text-slate-600 border border-slate-200 hover:bg-slate-50"
            }`}
          >
            All Categories ({isAdmin && filterStatus === "deactivated" ? deactivatedCount : activeCount})
          </button>
          {categories
            .filter((c) => {
              const count = isAdmin && filterStatus === "deactivated"
                ? (c.deactivated_product_count ?? 0)
                : (c.product_count ?? 0);
              if (showEmptyCategories) return true;
              return count > 0 || selectedCategory === c.id;
            })
            .map((c) => {
              const count = isAdmin && filterStatus === "deactivated"
                ? (c.deactivated_product_count ?? 0)
                : (c.product_count ?? 0);
              return (
                <button
                  key={c.id}
                  onClick={() => {
                    setSelectedCategory(c.id);
                    setSearch("");
                    setDebouncedSearch("");
                    setCurrentPage(1);
                  }}
                  className={`px-3.5 py-1.5 rounded-full text-xs font-medium whitespace-nowrap transition-colors cursor-pointer flex items-center gap-1.5 ${
                    selectedCategory === c.id
                      ? "bg-[#3C3489] text-white shadow-sm"
                      : "bg-white text-slate-600 border border-slate-200 hover:bg-slate-50"
                  }`}
                >
                  <span>{c.name}</span>
                  {c.has_dual_serial && (
                    <span className={`text-[10px] font-semibold px-1.5 py-0.2 rounded-full ${
                      selectedCategory === c.id ? "bg-white/20 text-white" : "bg-purple-100 text-purple-700"
                    }`}>
                      Dual
                    </span>
                  )}
                  <span className="opacity-70">({count})</span>
                </button>
              );
            })}
        </div>
      </div>

      {/* Products Grid */}
      <div ref={gridTopRef} className="scroll-mt-4" />

      {loading && products.length === 0 ? (
        <div className="bg-white border border-slate-200 rounded-2xl p-12 text-center text-slate-500 text-xs">
          Loading stock models...
        </div>
      ) : (
        <div className={`grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5 transition-opacity ${loading ? "opacity-60" : "opacity-100"}`}>
          {products.map((p) => (
          <div
            key={p.id}
            onClick={() => openSerialModal(p)}
            className={`group bg-white border rounded-2xl p-5 shadow-xs space-y-4 hover:shadow-md transition-all flex flex-col justify-between cursor-pointer ${
              p.is_active
                ? "border-slate-200/90 hover:border-indigo-400/80"
                : "border-amber-200/90 bg-amber-50/20 hover:border-amber-400/80"
            }`}
          >
            <div className="space-y-2">
              <div className="flex items-start justify-between gap-2 flex-wrap">
                <div className="flex items-center gap-1.5 flex-wrap">
                  <span className="text-[11px] font-semibold text-[#3C3489] bg-[#EEF2FF] px-2.5 py-0.5 rounded-full uppercase tracking-wider">
                    {p.category_name}
                  </span>
                  {p.tally_part_number && (
                    <span
                      className="text-[10px] font-mono text-slate-600 bg-slate-100 px-2 py-0.5 rounded-full"
                      title={`Part No: ${p.tally_part_number}`}
                    >
                      Part No: {p.tally_part_number}
                    </span>
                  )}
                  {p.source === "MANUAL" && (
                    <span
                      className="text-[10px] font-bold text-amber-800 bg-amber-100 border border-amber-300 px-2 py-0.5 rounded-full"
                      title="Added manually — not yet synced from TallyPrime"
                    >
                      NEW (Not in Tally)
                    </span>
                  )}
                  {p.has_dual_serial && (
                    <span className="text-[10px] font-semibold text-purple-700 bg-purple-50 border border-purple-200 px-2 py-0.5 rounded-full">
                      Dual Serial (Indoor / Outdoor)
                    </span>
                  )}
                  {p.serial_number_required === false && (
                    <span className="text-[10px] font-semibold text-slate-600 bg-slate-100 border border-slate-200 px-2 py-0.5 rounded-full">
                      No Serial Scan in Bills
                    </span>
                  )}
                  {!p.is_active && (
                    <span className="text-[10px] font-bold text-amber-800 bg-amber-100 border border-amber-300 px-2.5 py-0.5 rounded-full flex items-center gap-1 shadow-2xs">
                      <Archive size={11} className="text-amber-700" />
                      Deactivated
                    </span>
                  )}
                </div>
                <span className="text-[11px] font-semibold text-indigo-600 opacity-0 group-hover:opacity-100 transition-opacity flex items-center gap-0.5">
                  View Serials →
                </span>
              </div>

              {(() => {
                const displayModel = p.model.toLowerCase().startsWith(p.brand.toLowerCase())
                  ? p.model.slice(p.brand.length).replace(/^[:\s\-]+/, "") || p.model
                  : p.model;
                return (
                  <div>
                    <h3 className={`font-bold text-base tracking-tight leading-snug group-hover:text-indigo-900 transition-colors ${
                      p.is_active ? "text-slate-900" : "text-slate-700"
                    }`}>
                      {p.model.toLowerCase().startsWith(p.brand.toLowerCase()) ? p.model : `${p.brand} ${p.model}`}
                    </h3>
                    <div className="flex items-center gap-1.5 mt-0.5">
                      <p className="text-xs text-slate-500">
                        Model: <span className="font-medium text-slate-700">{displayModel}</span>
                      </p>
                      <button
                        type="button"
                        onClick={(e) => handleCopyModel(e, p.id, displayModel)}
                        className="p-1 rounded text-slate-400 hover:text-indigo-600 hover:bg-indigo-50 transition-colors cursor-pointer"
                        title={copiedModelId === p.id ? "Copied!" : "Copy Model"}
                        aria-label={`Copy model ${displayModel}`}
                      >
                        {copiedModelId === p.id ? (
                          <Check size={12} className="text-emerald-600" />
                        ) : (
                          <Copy size={12} />
                        )}
                      </button>
                    </div>
                  </div>
                );
              })()}

              {p.description && (
                <p className="text-xs text-slate-600 line-clamp-2 pt-1 font-normal">
                  {p.description}
                </p>
              )}
            </div>

            {/* Bottom count & Actions */}
            <div className="border-t border-slate-100 pt-3 flex items-center justify-between gap-2 flex-wrap">
              <div className="flex items-center gap-3 flex-wrap">
                <div>
                  <span className="text-[10px] font-semibold text-slate-400 uppercase tracking-wider block">
                    Physical Stock
                  </span>
                  <span className="text-base font-bold text-slate-900">
                    {Math.max(0, p.current_stock_qty)} <span className="text-[10px] font-normal text-slate-500">{p.unit}s</span>
                  </span>
                </div>

                <div className="h-6 w-px bg-slate-200" />

                <div title="Total dispatched units (both matched and recorded-only; halved for dual-serial AC)">
                  <span className="text-[10px] font-semibold text-emerald-600 uppercase tracking-wider block flex items-center gap-1">
                    <span className="inline-block w-1.5 h-1.5 rounded-full bg-emerald-500" />
                    Dispatched
                  </span>
                  <span className="text-base font-bold text-emerald-700">
                    {Math.max(0, p.dispatched_qty ?? 0)} <span className="text-[10px] font-normal text-emerald-600/80">{p.unit}s</span>
                  </span>
                </div>
              </div>

              <div className="flex items-center gap-1">
                <span className="text-[11px] text-slate-400 group-hover:text-indigo-600 font-medium px-2 py-1 rounded-lg bg-slate-50 group-hover:bg-indigo-50/60 transition-colors mr-1">
                  Inspect serials
                </span>
                {isAdmin && (
                  <>
                    {isImportEnabled && (
                      <button
                        onClick={(e) => {
                          e.stopPropagation();
                          openImportModal(p);
                        }}
                        className="p-1.5 rounded-lg text-indigo-600 hover:text-indigo-800 hover:bg-indigo-50 transition-colors cursor-pointer"
                        title="Import Serials for this Model"
                      >
                        <UploadCloud size={15} />
                      </button>
                    )}
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        openEditModal(p);
                      }}
                      className="p-1.5 rounded-lg text-slate-500 hover:text-slate-800 hover:bg-slate-100 transition-colors cursor-pointer"
                      title="Edit Product"
                    >
                      <Edit2 size={15} />
                    </button>
                    {p.is_active ? (
                      <button
                        onClick={(e) => {
                          e.stopPropagation();
                          handleDeactivate(p.id, p.name);
                        }}
                        className="p-1.5 rounded-lg text-slate-400 hover:text-rose-600 hover:bg-rose-50 transition-colors cursor-pointer"
                        title="Deactivate Product"
                      >
                        <Archive size={15} />
                      </button>
                    ) : (
                      <button
                        onClick={(e) => {
                          e.stopPropagation();
                          handleReactivate(p.id, p.name);
                        }}
                        className="p-1.5 rounded-lg text-emerald-600 hover:text-emerald-700 hover:bg-emerald-50 transition-colors cursor-pointer"
                        title="Reactivate Product Model"
                      >
                        <RotateCcw size={15} />
                      </button>
                    )}
                  </>
                )}
              </div>
            </div>
          </div>
        ))}
        </div>
      )}

      {products.length === 0 && !loading && (
        <div className="bg-white border border-slate-200 rounded-2xl p-12 text-center text-slate-400 space-y-3">
          <Layers size={32} className="mx-auto text-slate-300" />
          <p className="text-sm font-medium text-slate-600">No products match your filter.</p>
          <p className="text-xs text-slate-400">
            {search
              ? `No results for "${search}". Try searching by brand, partial model name, category, or SKU.`
              : "Try adjusting your category selection or filter status."}
          </p>
          {(search || selectedCategory !== "all") && (
            <button
              type="button"
              onClick={() => {
                setSearch("");
                setDebouncedSearch("");
                setSelectedCategory("all");
                setCurrentPage(1);
              }}
              className="mt-2 inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-lg bg-indigo-50 text-indigo-700 hover:bg-indigo-100 transition-colors cursor-pointer"
            >
              <RotateCcw size={13} />
              Reset filters
            </button>
          )}
        </div>
      )}

      {totalCounts.total > 0 && (
        <div className="px-4 py-3.5 bg-white border border-slate-200 rounded-2xl shadow-xs flex flex-col sm:flex-row items-center justify-between gap-3">
          <div className="text-xs text-slate-500 flex items-center gap-1.5">
            <span>Showing</span>
            <span className="font-bold text-slate-900">
              {((currentPage - 1) * pageSize + 1).toLocaleString()}
            </span>
            <span>-</span>
            <span className="font-bold text-slate-900">
              {Math.min(currentPage * pageSize, totalCounts.total).toLocaleString()}
            </span>
            <span>of</span>
            <span className="font-bold text-slate-900">{totalCounts.total.toLocaleString()}</span>
            <span>models</span>
          </div>

          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => handlePageChange(1)}
              disabled={currentPage === 1 || loading}
              className="p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-100 hover:text-slate-900 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
              title="First Page"
            >
              <ChevronsLeft size={15} />
            </button>

            <button
              type="button"
              onClick={() => handlePageChange(currentPage - 1)}
              disabled={currentPage === 1 || loading}
              className="p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-100 hover:text-slate-900 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
              title="Previous Page"
            >
              <ChevronLeft size={15} />
            </button>

            <div className="flex items-center gap-1 mx-1">
              {getProductPageNumbers().map((pg, idx) => {
                if (pg === "...") {
                  return (
                    <span key={`dots-${idx}`} className="px-2 py-1 text-xs text-slate-400">
                      ...
                    </span>
                  );
                }
                const pageNum = Number(pg);
                const isActive = pageNum === currentPage;
                return (
                  <button
                    key={`page-${pageNum}`}
                    type="button"
                    onClick={() => handlePageChange(pageNum)}
                    disabled={loading}
                    className={`min-w-[32px] h-8 px-2 text-xs font-semibold rounded-lg transition-all ${
                      isActive
                        ? "bg-[#3C3489] text-white shadow-sm"
                        : "bg-white border border-slate-200 text-slate-700 hover:bg-slate-100 hover:text-slate-900"
                    }`}
                  >
                    {pageNum}
                  </button>
                );
              })}
            </div>

            <button
              type="button"
              onClick={() => handlePageChange(currentPage + 1)}
              disabled={currentPage >= totalPages || loading}
              className="p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-100 hover:text-slate-900 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
              title="Next Page"
            >
              <ChevronRight size={15} />
            </button>

            <button
              type="button"
              onClick={() => handlePageChange(totalPages)}
              disabled={currentPage >= totalPages || loading}
              className="p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-100 hover:text-slate-900 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
              title="Last Page"
            >
              <ChevronsRight size={15} />
            </button>
          </div>

          <form onSubmit={handleJumpSubmit} className="flex items-center gap-1.5 text-xs">
            <span className="text-slate-500">Go to:</span>
            <input
              type="number"
              min={1}
              max={totalPages}
              value={jumpPageInput}
              onChange={(e) => setJumpPageInput(e.target.value)}
              placeholder={String(currentPage)}
              className="w-14 px-2 py-1 text-center font-medium text-xs rounded-lg border border-slate-200 bg-white focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
            />
            <button
              type="submit"
              disabled={loading}
              className="px-2.5 py-1 text-xs font-semibold rounded-lg bg-white border border-slate-200 text-slate-700 hover:bg-slate-100 hover:text-slate-900 disabled:opacity-40 transition-all cursor-pointer shadow-xs"
            >
              Go
            </button>
          </form>
        </div>
      )}

      {/* Product Add / Edit Modal */}
      <Modal
        isOpen={isModalOpen}
        onClose={() => setIsModalOpen(false)}
        title={editingProduct ? "Edit Product Model" : (modalMode === "bulk" ? "Excel & Bulk Model Parser" : "Add Product Model")}
        subtitle={editingProduct ? "Global Logistics Master Product Catalog" : (modalMode === "bulk" ? "Upload Excel (.xlsx, .csv) or paste model numbers under category & brand with default 0 opening stock" : "Global Logistics Master Product Catalog")}
        maxWidth={modalMode === "bulk" ? "2xl" : "lg"}
      >
        {!editingProduct && (
          <div className="flex items-center gap-2 border-b border-slate-100 pb-3 mb-4 -mt-1">
            <button
              type="button"
              onClick={() => { setModalMode("single"); setFormError(null); }}
              className={`px-3 py-1.5 text-xs font-semibold rounded-xl transition-all cursor-pointer ${
                modalMode === "single"
                  ? "bg-[#3C3489] text-white shadow-xs"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              Single Model
            </button>
            <button
              type="button"
              onClick={() => { setModalMode("bulk"); setFormError(null); }}
              className={`px-3 py-1.5 text-xs font-semibold rounded-xl transition-all cursor-pointer flex items-center gap-1.5 ${
                modalMode === "bulk"
                  ? "bg-[#3C3489] text-white shadow-xs"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              <FileSpreadsheet size={14} className={modalMode === "bulk" ? "text-emerald-300" : "text-emerald-600"} />
              <span>Excel & Bulk Parser</span>
              <span className={`text-[10px] px-1.5 py-0.2 rounded-full font-bold ${
                modalMode === "bulk" ? "bg-white/20 text-white" : "bg-emerald-100 text-emerald-800"
              }`}>
                Auto
              </span>
            </button>
          </div>
        )}

        {formError && (
          <div className="mb-4 p-3 rounded-xl bg-rose-50 border border-rose-200 text-rose-700 text-xs flex items-center gap-2">
            <AlertCircle size={15} />
            <span>{formError}</span>
          </div>
        )}

        {modalMode === "bulk" && !editingProduct ? (
          <form onSubmit={handleBulkSave} className="space-y-4">
            {bulkResult && (
              <div className="p-3.5 rounded-xl bg-emerald-50 border border-emerald-200 text-xs text-emerald-900 space-y-1 animate-fade-in">
                <p className="font-bold flex items-center gap-1.5 text-emerald-800">
                  <Check size={15} className="text-emerald-600" />
                  Successfully added {bulkResult.created_count} product model(s)!
                </p>
                {bulkResult.skipped_count > 0 && (
                  <p className="text-amber-800 text-[11px] bg-amber-50/80 p-2 rounded-lg border border-amber-200/60 mt-1">
                    ⚠️ {bulkResult.skipped_count} model(s) already existed and were skipped:{" "}
                    <span className="font-semibold">{bulkResult.skipped_models.join(", ")}</span>
                  </p>
                )}
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              {/* Category Selection */}
              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Category (Stock Group) *
                </label>
                <select
                  required
                  value={bulkCategory}
                  onChange={(e) => setBulkCategory(e.target.value)}
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                >
                  <option value="">Select Category...</option>
                  {categories
                    .slice()
                    .sort((a, b) => {
                      const aHas = (a.product_count ?? 0) > 0 ? 1 : 0;
                      const bHas = (b.product_count ?? 0) > 0 ? 1 : 0;
                      if (aHas !== bHas) return bHas - aHas;
                      return a.name.localeCompare(b.name);
                    })
                    .map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name} {c.has_dual_serial ? "(Dual Serial)" : ""} {(c.product_count ?? 0) === 0 ? "• (0 models)" : `(${c.product_count})`}
                      </option>
                    ))}
                </select>
              </div>

              {/* Brand Selection */}
              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Brand Name *
                </label>
                <input
                  type="text"
                  required
                  value={bulkBrand}
                  onChange={(e) => setBulkBrand(e.target.value)}
                  placeholder="e.g. ROCKWELL, FORMENTY"
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                />
                {existingBrands.length > 0 && (
                  <div className="flex items-center gap-1.5 flex-wrap mt-1.5">
                    <span className="text-[10px] text-slate-400 font-medium">Quick select:</span>
                    {existingBrands.map((b) => (
                      <button
                        key={b}
                        type="button"
                        onClick={() => setBulkBrand(b)}
                        className={`text-[11px] px-2 py-0.5 rounded-md font-semibold transition-colors cursor-pointer ${
                          bulkBrand.trim().toLowerCase() === b.toLowerCase()
                            ? "bg-[#3C3489] text-white"
                            : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                        }`}
                      >
                        {b}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </div>

            {/* Excel File Upload & Auto-Parser Area */}
            <div className="p-3 sm:p-3.5 rounded-xl bg-gradient-to-br from-emerald-50/60 via-white to-indigo-50/40 border border-emerald-200/80 space-y-2.5">
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5">
                <div>
                  <h3 className="text-xs font-bold text-slate-900 flex items-center gap-1.5">
                    <FileSpreadsheet size={16} className="text-emerald-600" />
                    <span>Upload Excel File (.xlsx, .xls, .csv)</span>
                  </h3>
                  <p className="text-[11px] text-slate-500 mt-0.5">
                    Select your Excel sheet to automatically detect and extract model numbers.
                  </p>
                </div>

                <div>
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept=".xlsx, .xls, .csv"
                    onChange={handleExcelFileChange}
                    className="hidden"
                  />
                  <button
                    type="button"
                    onClick={() => fileInputRef.current?.click()}
                    className="px-3.5 py-1.5 text-xs font-semibold rounded-xl bg-white border border-emerald-300 text-emerald-800 hover:bg-emerald-50 shadow-2xs transition-all cursor-pointer flex items-center gap-1.5 shrink-0"
                  >
                    <Upload size={13} className="text-emerald-600" />
                    <span>{excelFileName ? "Choose Different Excel" : "Browse Excel File"}</span>
                  </button>
                </div>
              </div>

              {/* If Excel file loaded */}
              {excelFileName && (
                <div className="pt-2.5 border-t border-emerald-100 flex flex-wrap items-center justify-between gap-3 text-xs animate-fade-in">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-semibold text-slate-700 bg-white px-2.5 py-1 rounded-lg border border-slate-200 flex items-center gap-1.5 shadow-2xs">
                      <FileSpreadsheet size={13} className="text-emerald-600" />
                      {excelFileName}
                    </span>
                    <span className="text-[11px] font-bold text-emerald-700 bg-emerald-100/70 px-2.5 py-0.5 rounded-full border border-emerald-300/80">
                      ✓ {parsedBulkModels.length} model(s) extracted
                    </span>
                  </div>

                  <div className="flex items-center gap-2.5 flex-wrap">
                    {/* Sheet selector if multiple */}
                    {excelSheets.length > 1 && (
                      <div className="flex items-center gap-1.5">
                        <span className="text-[11px] text-slate-500 font-medium">Sheet:</span>
                        <select
                          value={excelSelectedSheet}
                          onChange={(e) => {
                            const s = e.target.value;
                            setExcelSelectedSheet(s);
                            if (excelWorkbook) parseSheetData(excelWorkbook, s);
                          }}
                          className="text-xs px-2.5 py-1 bg-white border border-slate-200 rounded-lg focus:outline-none focus:ring-1 focus:ring-emerald-500 font-medium"
                        >
                          {excelSheets.map((sh) => (
                            <option key={sh} value={sh}>{sh}</option>
                          ))}
                        </select>
                      </div>
                    )}

                    {/* Column selector */}
                    {excelColumns.length > 0 && (
                      <div className="flex items-center gap-1.5">
                        <span className="text-[11px] text-slate-500 font-medium">Model Column:</span>
                        <select
                          value={excelSelectedColumn}
                          onChange={(e) => {
                            const col = e.target.value;
                            setExcelSelectedColumn(col);
                            if (excelWorkbook && excelSelectedSheet) {
                              parseSheetData(excelWorkbook, excelSelectedSheet, col);
                            }
                          }}
                          className="text-xs font-semibold px-2.5 py-1 bg-white border border-emerald-400 rounded-lg text-emerald-950 focus:outline-none focus:ring-1 focus:ring-emerald-500"
                        >
                          {excelColumns.map((c) => (
                            <option key={c} value={c}>{c}</option>
                          ))}
                        </select>
                      </div>
                    )}
                  </div>
                </div>
              )}
            </div>

            {/* Model Numbers Textarea (Parcel) */}
            <div>
              <div className="flex items-center justify-between mb-1">
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600">
                  Model Numbers (Extracted from Excel or paste manually) *
                </label>
                {parsedBulkModels.length > 0 && (
                  <span className="text-xs font-bold text-emerald-700 bg-emerald-50 px-2.5 py-0.5 rounded-full border border-emerald-200 flex items-center gap-1">
                    <Package size={13} />
                    {parsedBulkModels.length} Model{parsedBulkModels.length > 1 ? "s" : ""} Ready
                  </span>
                )}
              </div>
              <textarea
                required
                rows={4}
                value={bulkText}
                onChange={(e) => setBulkText(e.target.value)}
                placeholder={"Model numbers extracted from your Excel sheet will appear here, or you can paste directly.\nExample:\nGFR1210F\nGFR 450 DDUC-5S\nGFR 550 DDUC5S"}
                className="w-full font-mono text-xs px-3.5 py-2 rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489] leading-relaxed placeholder:font-sans placeholder:text-slate-400"
              />
              <p className="text-[11px] text-slate-500 mt-0.5">
                You can review, edit, or delete any model above before saving. Duplicates are filtered out automatically.
              </p>
            </div>

            {/* Preview Chip Tags */}
            {parsedBulkModels.length > 0 && (
              <div className="p-3 rounded-xl bg-slate-50 border border-slate-200/80 space-y-1.5 max-h-32 overflow-y-auto">
                <div className="flex items-center justify-between text-[11px] text-slate-500 font-medium">
                  <span>Parsed Models Preview ({parsedBulkModels.length}):</span>
                  {bulkBrand.trim() && (
                    <span className="text-indigo-700 font-semibold">
                      Full Name: "{bulkBrand.trim()} &lt;Model&gt;"
                    </span>
                  )}
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {parsedBulkModels.slice(0, 30).map((m, idx) => (
                    <span
                      key={idx}
                      className="text-[11px] font-mono font-medium bg-white border border-slate-200 px-2 py-0.5 rounded-md text-slate-800 shadow-2xs"
                    >
                      {m}
                    </span>
                  ))}
                  {parsedBulkModels.length > 30 && (
                    <span className="text-[11px] font-medium bg-slate-200 text-slate-600 px-2 py-0.5 rounded-md">
                      +{parsedBulkModels.length - 30} more
                    </span>
                  )}
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              {/* Old Stock Number (Opening Qty) */}
              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Old Stock Number (Opening Qty)
                </label>
                <input
                  type="number"
                  min="0"
                  value={bulkOpeningQty}
                  onChange={(e) => setBulkOpeningQty(parseInt(e.target.value) || 0)}
                  placeholder="0 (Default)"
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                />
                <span className="text-[11px] text-slate-500 mt-0.5 block">
                  Defaults to 0. Applied as opening stock for all models in this parcel.
                </span>
              </div>

              {/* Description */}
              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Description / Remarks (Optional)
                </label>
                <input
                  type="text"
                  value={bulkDescription}
                  onChange={(e) => setBulkDescription(e.target.value)}
                  placeholder="e.g. 2026 Models, standard warranty"
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                />
              </div>
            </div>

            <div className="pt-4 border-t border-slate-100 flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => setIsModalOpen(false)}
                className="px-4 py-2 text-xs font-medium text-slate-600 hover:bg-slate-100 rounded-xl transition-colors cursor-pointer"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={submitting || parsedBulkModels.length === 0}
                className="px-5 py-2 text-xs font-semibold text-white bg-[#3C3489] hover:bg-[#312B72] rounded-xl shadow-xs transition-colors cursor-pointer disabled:opacity-50 flex items-center gap-1.5"
              >
                {submitting ? (
                  "Adding Models..."
                ) : (
                  <>
                    <Layers size={14} />
                    <span>
                      Add {parsedBulkModels.length > 0 ? `${parsedBulkModels.length} Models` : "Models"}
                    </span>
                  </>
                )}
              </button>
            </div>
          </form>
        ) : (
          <form onSubmit={handleSave} className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Brand Name *
                </label>
                <input
                  type="text"
                  required
                  value={formData.brand}
                  onChange={(e) => setFormData({ ...formData, brand: e.target.value })}
                  placeholder="e.g. Samsung, LG, IFB"
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                />
              </div>

              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Category (Stock Group) *
                </label>
                <select
                  required
                  value={formData.category_id}
                  onChange={(e) => {
                    const nextCatId = e.target.value;
                    const pickedCat = categories.find((c) => c.id === nextCatId);
                    setFormData({
                      ...formData,
                      category_id: nextCatId,
                      has_dual_serial: pickedCat ? Boolean(pickedCat.has_dual_serial) : formData.has_dual_serial,
                    });
                  }}
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                >
                  {categories
                    .slice()
                    .sort((a, b) => {
                      const aHas = (a.product_count ?? 0) > 0 ? 1 : 0;
                      const bHas = (b.product_count ?? 0) > 0 ? 1 : 0;
                      if (aHas !== bHas) return bHas - aHas;
                      return a.name.localeCompare(b.name);
                    })
                    .map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name} {(c.product_count ?? 0) === 0 ? "• (0 models)" : `(${c.product_count})`}
                      </option>
                    ))}
                </select>
              </div>

              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Model Number *
                </label>
                <input
                  type="text"
                  required
                  value={formData.model}
                  onChange={(e) => setFormData({ ...formData, model: e.target.value })}
                  placeholder="e.g. UA43T5350"
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                />
              </div>

              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Old Stock Number (Opening Qty)
                </label>
                <input
                  type="number"
                  min="0"
                  disabled={editingProduct?.has_had_inward && !isAdmin}
                  value={formData.opening_stock_qty}
                  onChange={(e) => setFormData({ ...formData, opening_stock_qty: parseInt(e.target.value) || 0 })}
                  placeholder="0"
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489] disabled:bg-slate-50 disabled:text-slate-400"
                />
                {editingProduct?.has_had_inward && (
                  isAdmin ? (
                    <span className="text-[11px] text-amber-700 font-medium mt-1.5 flex items-center gap-1.5 bg-amber-50 px-2.5 py-1.5 rounded-lg border border-amber-200">
                      <AlertCircle className="w-3.5 h-3.5 text-amber-600 shrink-0" />
                      Scanning has started. Changing this will recalculate live stock with confirmation.
                    </span>
                  ) : (
                    <span className="text-[11px] text-slate-400 mt-1 block">
                      Locked: inward transactions have started (Admin only).
                    </span>
                  )
                )}
              </div>

              <div className="sm:col-span-2 p-3 bg-slate-50 border border-slate-200 rounded-xl space-y-2">
                <div className="flex items-center justify-between gap-2 flex-wrap">
                  <span className="text-xs font-semibold uppercase tracking-wider text-slate-600">
                    Serial Scanning Mode *
                  </span>
                  <span className={`text-[10px] font-bold px-2 py-0.5 rounded-full border ${
                    formData.has_dual_serial
                      ? "bg-purple-50 text-purple-700 border-purple-200"
                      : "bg-white text-slate-600 border-slate-200"
                  }`}>
                    {formData.has_dual_serial ? "Dual Serial (Indoor / Outdoor)" : "Single Serial"}
                  </span>
                </div>
                <div className="grid grid-cols-2 gap-2">
                  <button
                    type="button"
                    onClick={() => setFormData({ ...formData, has_dual_serial: false })}
                    className={`px-3 py-2 rounded-xl border text-left transition-all cursor-pointer ${
                      !formData.has_dual_serial
                        ? "bg-[#3C3489] text-white border-[#3C3489] shadow-xs"
                        : "bg-white text-slate-700 border-slate-200 hover:bg-slate-100"
                    }`}
                  >
                    <div className="text-xs font-bold">Single Serial</div>
                    <div className={`text-[10px] mt-0.5 ${!formData.has_dual_serial ? "text-indigo-100" : "text-slate-500"}`}>
                      1 serial per unit
                    </div>
                  </button>
                  <button
                    type="button"
                    onClick={() => setFormData({ ...formData, has_dual_serial: true })}
                    className={`px-3 py-2 rounded-xl border text-left transition-all cursor-pointer ${
                      formData.has_dual_serial
                        ? "bg-purple-700 text-white border-purple-700 shadow-xs"
                        : "bg-white text-slate-700 border-slate-200 hover:bg-slate-100"
                    }`}
                  >
                    <div className="text-xs font-bold">Dual Serial (AC)</div>
                    <div className={`text-[10px] mt-0.5 ${formData.has_dual_serial ? "text-purple-100" : "text-slate-500"}`}>
                      Indoor + Outdoor (2 serials)
                    </div>
                  </button>
                </div>
                {(() => {
                  const selectedCat = categories.find((c) => c.id === formData.category_id);
                  if (selectedCat && Boolean(selectedCat.has_dual_serial) !== formData.has_dual_serial) {
                    return (
                      <p className="text-[11px] text-indigo-700 font-medium">
                        Saving will place this model in a {formData.has_dual_serial ? "Dual Serial" : "Single Serial"} category so other models in "{selectedCat.name}" stay unchanged.
                      </p>
                    );
                  }
                  return null;
                })()}
              </div>

              {isAdmin && (
                <div className="sm:col-span-2 p-3.5 bg-slate-50 border border-slate-200 rounded-xl flex items-center justify-between gap-4">
                  <div className="space-y-0.5">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-xs font-semibold uppercase tracking-wider text-slate-700">
                        Show in Bills (Scan Serial)
                      </span>
                      <span className={`text-[10px] font-bold px-2 py-0.5 rounded-full border ${
                        formData.serial_number_required
                          ? "bg-emerald-50 text-emerald-700 border-emerald-200"
                          : "bg-slate-200 text-slate-700 border-slate-300"
                      }`}>
                        {formData.serial_number_required ? "ON — Scan Required" : "OFF — No Scan Needed"}
                      </span>
                    </div>
                    <p className="text-[11px] text-slate-500">
                      {formData.serial_number_required
                        ? "When this item is billed in Tally, staff must scan its serial number before dispatching."
                        : "When billed in Tally, this item skips serial scanning automatically (not required to scan)."}
                    </p>
                  </div>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={formData.serial_number_required}
                    onClick={() =>
                      setFormData({
                        ...formData,
                        serial_number_required: !formData.serial_number_required,
                      })
                    }
                    className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors cursor-pointer ${
                      formData.serial_number_required ? "bg-[#3C3489]" : "bg-slate-300"
                    }`}
                  >
                    <span
                      className={`inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform ${
                        formData.serial_number_required ? "translate-x-6" : "translate-x-1"
                      }`}
                    />
                  </button>
                </div>
              )}

              <div className="sm:col-span-2">
                <label className="block text-xs font-semibold uppercase tracking-wider text-slate-600 mb-1">
                  Description / Remarks
                </label>
                <textarea
                  rows={3}
                  value={formData.description}
                  onChange={(e) => setFormData({ ...formData, description: e.target.value })}
                  placeholder="Optional notes or warranty details..."
                  className="w-full px-3 py-2 text-sm rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                />
              </div>

              {editingProduct && isAdmin && (
                <div className="sm:col-span-2 p-3 bg-slate-50 border border-slate-200 rounded-xl">
                  <label className="flex items-center gap-2.5 cursor-pointer select-none">
                    <input
                      type="checkbox"
                      checked={formData.is_active}
                      onChange={(e) => setFormData({ ...formData, is_active: e.target.checked })}
                      className="w-4 h-4 rounded text-[#3C3489] focus:ring-[#3C3489] cursor-pointer"
                    />
                    <div>
                      <span className="text-xs font-semibold text-slate-800">
                        {formData.is_active ? "Model is Active" : "Model is Deactivated"}
                      </span>
                      <p className="text-[11px] text-slate-500">
                        {formData.is_active
                          ? "Available for staff inward & outward scanning."
                          : "Deactivated: hidden from staff scanning while preserving history."}
                      </p>
                    </div>
                  </label>
                </div>
              )}
            </div>

              {editingProduct && isAdmin && (
                <div className="sm:col-span-2 border border-indigo-200 bg-indigo-50/40 rounded-xl overflow-hidden">
                  <button
                    type="button"
                    onClick={() => setShowMergeSection((prev) => !prev)}
                    className="w-full px-3.5 py-2.5 flex items-center justify-between text-left hover:bg-indigo-50/80 transition-colors cursor-pointer"
                  >
                    <span className="flex items-center gap-2 text-xs font-semibold text-indigo-900">
                      <GitMerge size={14} className="text-indigo-600" />
                      Move Data to Another Model Number
                    </span>
                    <span className="text-[11px] font-medium text-indigo-600">
                      {showMergeSection ? "Hide" : "Move data"}
                    </span>
                  </button>

                  {showMergeSection && (
                    <div className="px-3.5 pb-3.5 pt-2 border-t border-indigo-200/70 space-y-2.5 bg-white/80">
                      <p className="text-[11px] text-slate-600 leading-relaxed">
                        Move all serials, inward/outward history, returns, Tally bills, and stock from{" "}
                        <span className="font-semibold text-slate-900">{formatProductLabel(editingProduct)}</span>{" "}
                        ({editingProduct.category_name}) into the selected model below and remove this duplicate.
                      </p>

                      <div className="relative">
                        <Search size={13} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
                        <input
                          type="text"
                          value={mergeSearch}
                          onChange={(e) => {
                            setMergeSearch(e.target.value);
                            setMergeTarget(null);
                          }}
                          placeholder="Search target model no, name, or brand..."
                          className="w-full pl-8 pr-3 py-1.5 text-xs rounded-lg border border-slate-200 bg-white focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489]"
                        />
                      </div>

                      <div className="max-h-44 overflow-y-auto border border-slate-200 rounded-lg divide-y divide-slate-100 bg-white">
                        {mergeSearching ? (
                          <div className="p-3 text-center text-[11px] text-slate-500">
                            Searching matching models...
                          </div>
                        ) : mergeCandidates.length === 0 ? (
                          <div className="p-3 text-center text-[11px] text-slate-400">
                            No other matching models found.
                          </div>
                        ) : (
                          mergeCandidates.map((cand) => {
                            const selected = mergeTarget?.id === cand.id;
                            return (
                              <button
                                key={cand.id}
                                type="button"
                                onClick={() => setMergeTarget(cand)}
                                className={`w-full text-left px-3 py-2 flex items-center justify-between gap-2 transition-colors cursor-pointer ${
                                  selected ? "bg-indigo-50" : "hover:bg-slate-50"
                                }`}
                              >
                                <div className="min-w-0">
                                  <div className="flex items-center gap-1.5 flex-wrap">
                                    <span className="text-xs font-semibold text-slate-900 truncate">
                                      {formatProductLabel(cand)}
                                    </span>
                                    <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-slate-100 text-slate-600">
                                      {cand.category_name}
                                    </span>
                                    {!cand.is_active && (
                                      <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">
                                        Deactivated
                                      </span>
                                    )}
                                  </div>
                                  <div className="text-[10px] text-slate-500 mt-0.5">
                                    Physical: {Math.max(0, cand.current_stock_qty)} • Dispatched: {cand.dispatched_qty ?? 0}
                                  </div>
                                </div>
                                {selected && (
                                  <Check size={15} className="text-indigo-600 shrink-0" />
                                )}
                              </button>
                            );
                          })
                        )}
                      </div>

                      {mergeTarget && (
                        <div className="flex items-center justify-between gap-2 pt-1">
                          <span className="text-[11px] font-medium text-indigo-900 truncate">
                            Selected: <strong>{mergeTarget.category_name}</strong> • {formatProductLabel(mergeTarget)}
                          </span>
                          <button
                            type="button"
                            onClick={handleMergeProduct}
                            disabled={merging || submitting}
                            className="px-3 py-1.5 text-xs font-semibold rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white transition-colors cursor-pointer disabled:opacity-50 shrink-0 flex items-center gap-1.5"
                          >
                            <GitMerge size={13} />
                            <span>{merging ? "Moving..." : "Move into Selected"}</span>
                          </button>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}

              <div className="sm:col-span-2 pt-2 border-t border-slate-100 flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => setIsModalOpen(false)}
                className="px-4 py-2 text-xs font-medium text-slate-600 hover:bg-slate-100 rounded-xl transition-colors cursor-pointer"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={submitting}
                className="px-4 py-2 text-xs font-semibold text-white bg-[#3C3489] hover:bg-[#312B72] rounded-xl shadow-sm transition-colors cursor-pointer disabled:opacity-50"
              >
                {submitting ? "Saving..." : "Save Product"}
              </button>
            </div>
          </form>
        )}
      </Modal>

      {/* Product Scanned Serials & Delete Modal */}
      {isSerialModalOpen && selectedProductForSerials && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5 bg-slate-900/50 backdrop-blur-xs animate-in fade-in duration-150">
          <div className="bg-white rounded-2xl border border-slate-200 shadow-2xl max-w-4xl w-full max-h-[90vh] flex flex-col overflow-hidden">
            
            {/* Modal Header */}
            <div className="p-5 bg-gradient-to-r from-slate-900 via-indigo-950 to-slate-900 text-white flex items-start justify-between gap-4 shrink-0">
              <div className="space-y-1">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-xs font-semibold px-2.5 py-0.5 rounded-full bg-indigo-500/30 text-indigo-200 border border-indigo-400/30 uppercase tracking-wider">
                    {selectedProductForSerials.category_name}
                  </span>
                  {selectedProductForSerials.has_dual_serial && (
                    <span className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-purple-500/30 text-purple-200 border border-purple-400/30">
                      Dual Serial Model
                    </span>
                  )}
                  <span className="text-xs font-bold px-2.5 py-0.5 rounded-full bg-white/10 text-white">
                    Physical Stock: {selectedProductForSerials.current_stock_qty} {selectedProductForSerials.unit}s
                  </span>
                  <span className="text-xs font-bold px-2.5 py-0.5 rounded-full bg-emerald-500/25 text-emerald-200 border border-emerald-400/40">
                    Dispatched: {Math.max(0, selectedProductForSerials.dispatched_qty ?? 0)} {selectedProductForSerials.unit}s
                  </span>
                </div>
                <h2 className="text-lg font-bold tracking-tight text-white flex items-center gap-2">
                  <Barcode size={20} className="text-indigo-400" />
                  {selectedProductForSerials.model.toLowerCase().startsWith(selectedProductForSerials.brand.toLowerCase())
                    ? selectedProductForSerials.model
                    : `${selectedProductForSerials.brand} ${selectedProductForSerials.model}`}
                </h2>
                <p className="text-xs text-slate-300">
                  Inspect and manage all scanned serial units for this product. You can delete incorrect or test scans.
                </p>
              </div>

              <div className="flex items-center gap-2 shrink-0">
                {isImportEnabled && isAdmin && (
                  <button
                    onClick={() => openImportModal(selectedProductForSerials)}
                    className="px-3 py-1.5 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white font-semibold text-xs flex items-center gap-1.5 shadow-sm transition-all cursor-pointer border border-indigo-400/30"
                    title="Import Recorded Serials for this Model"
                  >
                    <UploadCloud size={14} />
                    <span>Import Serials</span>
                  </button>
                )}
                <button
                  onClick={() => setIsSerialModalOpen(false)}
                  className="p-1.5 rounded-xl bg-white/10 text-slate-300 hover:text-white hover:bg-white/20 transition-colors cursor-pointer shrink-0"
                  title="Close"
                >
                  <X size={18} />
                </button>
              </div>
            </div>

            {/* Notification Banner */}
            {serialActionMsg && (
              <div className={`p-3 text-xs font-medium flex items-center gap-2 border-b shrink-0 ${
                serialActionMsg.type === "success" 
                  ? "bg-emerald-50 text-emerald-800 border-emerald-200" 
                  : "bg-rose-50 text-rose-800 border-rose-200"
              }`}>
                {serialActionMsg.type === "success" ? <Check size={15} className="text-emerald-600" /> : <AlertCircle size={15} className="text-rose-600" />}
                <span>{serialActionMsg.text}</span>
              </div>
            )}

            {/* Filter and Search Toolbar */}
            <div className="p-4 border-b border-slate-100 bg-slate-50/70 flex flex-col sm:flex-row items-center justify-between gap-3 shrink-0">
              <div className="relative w-full sm:w-72">
                <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
                <input
                  type="text"
                  placeholder="Filter serials, shop, ref..."
                  value={serialSearch}
                  onChange={(e) => {
                    setSerialSearch(e.target.value);
                    setSerialCurrentPage(1);
                  }}
                  className="w-full pl-8.5 pr-8 py-1.5 text-xs bg-white border border-slate-200 rounded-xl focus:outline-none focus:ring-1 focus:ring-indigo-800 focus:border-indigo-800 transition-all text-slate-800 placeholder-slate-400"
                />
                {serialSearch && (
                  <button
                    type="button"
                    onClick={() => {
                      setSerialSearch("");
                      setSerialCurrentPage(1);
                    }}
                    className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 p-0.5 rounded cursor-pointer"
                    title="Clear search"
                  >
                    <X size={13} />
                  </button>
                )}
              </div>

              {/* Status Filter Tabs */}
              <div className="flex items-center gap-1.5 overflow-x-auto w-full sm:w-auto">
                {(["all", "available", "dispatched", "other"] as const).map((tab) => {
                  const count = tab === "all"
                    ? productSerials.length
                    : tab === "available"
                    ? productSerials.filter((s) => s.status === "available").length
                    : tab === "dispatched"
                    ? productSerials.filter((s) => s.status === "dispatched").length
                    : productSerials.filter((s) => s.status !== "available" && s.status !== "dispatched").length;

                  const label = tab === "all" ? "All" : tab === "available" ? "In Stock" : tab === "dispatched" ? "Dispatched" : "Other";
                  const isActive = serialStatusFilter === tab;

                  return (
                    <button
                      key={tab}
                      onClick={() => {
                        setSerialStatusFilter(tab);
                        setSerialCurrentPage(1);
                      }}
                      className={`px-3 py-1 rounded-full text-xs font-semibold whitespace-nowrap transition-colors cursor-pointer ${
                        isActive
                          ? "bg-slate-900 text-white shadow-xs"
                          : "bg-white text-slate-600 border border-slate-200 hover:bg-slate-100"
                      }`}
                    >
                      {label} ({count})
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Serials Table Content */}
            <div className="overflow-y-auto flex-1 p-4">
              {serialsLoading ? (
                <div className="py-16 text-center text-xs text-slate-400 flex flex-col items-center justify-center gap-2">
                  <div className="w-6 h-6 border-2 border-indigo-900 border-t-transparent rounded-full animate-spin" />
                  <span>Loading scanned serial numbers...</span>
                </div>
              ) : filteredProductSerials.length === 0 ? (
                <div className="py-16 text-center text-slate-400 space-y-2">
                  <Package size={32} className="mx-auto text-slate-300" />
                  <p className="text-sm font-semibold text-slate-700">No scanned serial numbers found</p>
                  <p className="text-xs text-slate-400">
                    {productSerials.length === 0
                      ? "No serial numbers have been scanned for this product model yet."
                      : "No serial numbers match the current filter."}
                  </p>
                </div>
              ) : (
                <div className="border border-slate-200 rounded-xl overflow-hidden shadow-xs">
                  <table className="w-full text-left border-collapse text-xs">
                    <thead>
                      <tr className="bg-slate-50 border-b border-slate-200 text-slate-500 font-semibold uppercase tracking-wider text-[11px]">
                        <th className="py-2.5 px-3 w-10 text-center">#</th>
                        <th className="py-2.5 px-3">Serial Number</th>
                        <th className="py-2.5 px-3">Unit Type</th>
                        <th className="py-2.5 px-3">Status</th>
                        <th className="py-2.5 px-3">Inward Details</th>
                        <th className="py-2.5 px-3">Outward Dispatch</th>
                        <th className="py-2.5 px-3 text-right">Action</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 font-medium text-slate-700">
                      {paginatedProductSerials.map((sn, idx) => {
                        const isDeleting = deletingSerialId === sn.id;
                        const rowNumber = (safeSerialPage - 1) * SERIALS_PER_PAGE + idx + 1;
                        return (
                          <tr key={sn.id} className="hover:bg-slate-50/80 transition-colors">
                            <td className="py-2.5 px-3 text-center text-slate-400 font-mono text-[11px]">
                              {rowNumber}
                            </td>
                            {/* Serial Number & Copy */}
                            <td className="py-2.5 px-3">
                              <div className="flex items-center gap-1.5">
                                <span className="font-mono font-bold text-slate-900 text-xs">
                                  {sn.serial_number}
                                </span>
                                <button
                                  onClick={() => handleCopySerial(sn.serial_number)}
                                  className="p-1 rounded text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition-colors cursor-pointer"
                                  title="Copy Serial"
                                >
                                  {copiedSerial === sn.serial_number ? (
                                    <Check size={12} className="text-emerald-600" />
                                  ) : (
                                    <Copy size={12} />
                                  )}
                                </button>
                              </div>
                              <span className="text-[10px] text-slate-400 block mt-0.5">
                                Scanned: {new Date(sn.scanned_at).toLocaleDateString("en-IN", { month: "short", day: "numeric", year: "numeric" })}
                              </span>
                            </td>

                            {/* Unit Type */}
                            <td className="py-2.5 px-3">
                              {sn.unit_type && ["indoor", "outdoor"].includes(sn.unit_type.toLowerCase()) ? (
                                <span className={`text-[10px] font-bold px-2 py-0.5 rounded-full uppercase ${
                                  sn.unit_type.toLowerCase() === "indoor"
                                    ? "bg-indigo-50 text-indigo-700 border border-indigo-200"
                                    : "bg-teal-50 text-teal-700 border border-teal-200"
                                }`}>
                                  {sn.unit_type}
                                </span>
                              ) : (
                                <span className="text-slate-400 text-[11px]">-</span>
                              )}
                            </td>

                            {/* Status */}
                            <td className="py-2.5 px-3">
                              <span className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-semibold border ${
                                sn.status === "available"
                                  ? "bg-emerald-50 text-emerald-700 border-emerald-200"
                                  : sn.status === "dispatched"
                                  ? "bg-amber-50 text-amber-700 border-amber-200"
                                  : sn.status === "damaged"
                                  ? "bg-rose-50 text-rose-700 border-rose-200"
                                  : "bg-slate-100 text-slate-700 border-slate-200"
                              }`}>
                                <span className={`w-1.5 h-1.5 rounded-full ${
                                  sn.status === "available"
                                    ? "bg-emerald-500"
                                    : sn.status === "dispatched"
                                    ? "bg-amber-500"
                                    : sn.status === "damaged"
                                    ? "bg-rose-500"
                                    : "bg-slate-400"
                                }`} />
                                {sn.status_label}
                              </span>
                            </td>

                            {/* Inward Details */}
                            <td className="py-2.5 px-3 text-[11px] text-slate-600">
                              {sn.inward_date ? (
                                <div>
                                  <div className="font-semibold text-slate-800">{sn.inward_date}</div>
                                  <div className="text-[10px] text-slate-400 font-mono">
                                    {sn.inward_ref ? `Ref: ${sn.inward_ref}` : "Inward Scan"}
                                  </div>
                                </div>
                              ) : (
                                <span className="text-slate-400 text-[10px] italic">Opening stock / Pre-go-live</span>
                              )}
                            </td>

                            {/* Outward Details */}
                            <td className="py-2.5 px-3 text-[11px] text-slate-600">
                              {sn.shop_name ? (
                                <div>
                                  <div className="font-semibold text-slate-800 flex items-center gap-1">
                                    <Building2 size={12} className="text-slate-400" />
                                    {sn.shop_name}{sn.shop_city ? ` (${sn.shop_city})` : ""}
                                  </div>
                                  <div className="text-[10px] text-slate-400">
                                    {sn.outward_date} {sn.delivery_ref ? `• ${sn.delivery_ref}` : ""}
                                  </div>
                                </div>
                              ) : (
                                <span className="text-slate-400 text-[10px] italic">In Godown</span>
                              )}
                            </td>

                            {/* Action: Delete */}
                            <td className="py-2.5 px-3 text-right">
                              {isAdmin && (
                                <button
                                  onClick={() => handleDeleteSerial(sn)}
                                  disabled={isDeleting}
                                  className="inline-flex items-center gap-1 px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:text-white bg-rose-50 hover:bg-rose-600 border border-rose-200 rounded-lg transition-colors cursor-pointer disabled:opacity-50"
                                  title="Permanently delete serial"
                                >
                                  <Trash2 size={12} />
                                  <span>{isDeleting ? "Deleting..." : "Delete"}</span>
                                </button>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            {/* Modal Footer with Pagination (50 per page) */}
            <div className="p-4 bg-slate-50 border-t border-slate-100 flex flex-col sm:flex-row items-center justify-between gap-3 text-xs text-slate-500 shrink-0">
              <div className="flex items-center gap-2">
                <span>
                  Showing <span className="font-semibold text-slate-800">{filteredProductSerials.length === 0 ? 0 : ((safeSerialPage - 1) * SERIALS_PER_PAGE + 1).toLocaleString()} – {Math.min(safeSerialPage * SERIALS_PER_PAGE, filteredProductSerials.length).toLocaleString()}</span> of <span className="font-bold text-slate-900">{filteredProductSerials.length.toLocaleString()}</span> serials
                </span>
                {totalSerialPages > 1 && (
                  <span className="hidden sm:inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold bg-indigo-50 text-[#3C3489] border border-indigo-100">
                    Page {safeSerialPage} of {totalSerialPages}
                  </span>
                )}
              </div>

              {/* Pagination Controls */}
              {totalSerialPages > 1 && (
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => setSerialCurrentPage((p) => Math.max(p - 1, 1))}
                    disabled={safeSerialPage === 1}
                    className="p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-100 disabled:opacity-40 disabled:cursor-not-allowed transition-all cursor-pointer"
                    title="Previous 50"
                  >
                    <ChevronLeft size={14} />
                  </button>

                  <div className="flex items-center gap-1">
                    {getSerialPageNumbers().map((pg, idx) => {
                      if (pg === "...") {
                        return (
                          <span key={`dots-${idx}`} className="px-1.5 py-0.5 text-xs text-slate-400">
                            ...
                          </span>
                        );
                      }
                      const pageNum = Number(pg);
                      const isActive = pageNum === safeSerialPage;
                      return (
                        <button
                          key={`page-${pageNum}`}
                          type="button"
                          onClick={() => setSerialCurrentPage(pageNum)}
                          className={`min-w-[28px] h-7 px-1.5 text-xs font-semibold rounded-lg transition-all cursor-pointer ${
                            isActive
                              ? "bg-[#3C3489] text-white shadow-xs"
                              : "bg-white border border-slate-200 text-slate-700 hover:bg-slate-100"
                          }`}
                        >
                          {pageNum}
                        </button>
                      );
                    })}
                  </div>

                  <button
                    type="button"
                    onClick={() => setSerialCurrentPage((p) => Math.min(p + 1, totalSerialPages))}
                    disabled={safeSerialPage === totalSerialPages}
                    className="p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-100 disabled:opacity-40 disabled:cursor-not-allowed transition-all cursor-pointer"
                    title="Next 50"
                  >
                    <ChevronRight size={14} />
                  </button>
                </div>
              )}

              <button
                onClick={() => setIsSerialModalOpen(false)}
                className="px-4 py-2 bg-slate-900 text-white font-semibold rounded-xl hover:bg-slate-800 transition-colors cursor-pointer w-full sm:w-auto text-center"
              >
                Done
              </button>
            </div>

          </div>
        </div>
      )}

      {/* Dedicated Import Serials for Model Modal */}
      {isImportModalOpen && importProduct && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5 bg-slate-900/60 backdrop-blur-xs animate-in fade-in duration-150">
          <div className="bg-white rounded-2xl border border-slate-200 shadow-2xl max-w-2xl w-full max-h-[92vh] flex flex-col overflow-hidden">
            
            {/* Modal Header */}
            <div className="p-5 bg-gradient-to-r from-slate-900 via-indigo-950 to-slate-900 text-white flex items-start justify-between gap-4 shrink-0">
              <div className="space-y-1">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-xs font-semibold px-2.5 py-0.5 rounded-full bg-indigo-500/30 text-indigo-200 border border-indigo-400/30 uppercase tracking-wider">
                    {importProduct.brand}
                  </span>
                  <span className="text-xs font-bold px-2.5 py-0.5 rounded-full bg-white/10 text-white">
                    Physical Stock: {importProduct.current_stock_qty} {importProduct.unit}s
                  </span>
                </div>
                <h2 className="text-lg font-bold tracking-tight text-white flex items-center gap-2">
                  <UploadCloud size={20} className="text-indigo-400" />
                  Import Serials — {importProduct.model.toLowerCase().startsWith(importProduct.brand.toLowerCase()) ? importProduct.model : `${importProduct.brand} ${importProduct.model}`}
                </h2>
                <p className="text-xs text-slate-300">
                  Record inwarded, dispatched, returned, or damaged serial numbers for this specific model.
                </p>
              </div>

              <button
                onClick={() => setIsImportModalOpen(false)}
                className="p-1.5 rounded-xl bg-white/10 text-slate-300 hover:text-white hover:bg-white/20 transition-colors cursor-pointer shrink-0"
                title="Close"
              >
                <X size={18} />
              </button>
            </div>

            {/* Modal Body */}
            <div className="p-6 overflow-y-auto space-y-6 flex-1">
              {importSuccessResult ? (
                /* Success View */
                <div className="py-6 flex flex-col items-center justify-center text-center space-y-4">
                  <div className="w-14 h-14 bg-emerald-100 rounded-full flex items-center justify-center text-emerald-600 shadow-sm">
                    <CheckCircle2 size={32} />
                  </div>
                  <div>
                    <h3 className="text-base font-bold text-slate-900">Serial Import Completed</h3>
                    <p className="text-xs text-slate-600 mt-1 max-w-md">{importSuccessResult.message}</p>
                  </div>

                  <div className="grid grid-cols-3 gap-3 w-full max-w-md pt-2">
                    <div className="p-3 rounded-xl bg-emerald-50 border border-emerald-200">
                      <span className="text-[10px] font-bold text-emerald-800 uppercase block">Recorded</span>
                      <span className="text-xl font-extrabold text-emerald-700">{importSuccessResult.imported_count}</span>
                    </div>
                    <div className="p-3 rounded-xl bg-slate-50 border border-slate-200">
                      <span className="text-[10px] font-bold text-slate-600 uppercase block">Skipped Exists</span>
                      <span className="text-xl font-extrabold text-slate-700">{importSuccessResult.skipped_existing_count}</span>
                    </div>
                    <div className="p-3 rounded-xl bg-indigo-50 border border-indigo-200">
                      <span className="text-[10px] font-bold text-indigo-800 uppercase block">Updated Stock</span>
                      <span className="text-xl font-extrabold text-indigo-700">{importSuccessResult.new_stock}</span>
                    </div>
                  </div>

                  <div className="pt-4 flex items-center gap-3">
                    <button
                      type="button"
                      onClick={() => {
                        setImportSuccessResult(null);
                        setImportSerialsText("");
                      }}
                      className="px-4 py-2 border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 font-semibold text-xs rounded-xl transition-colors cursor-pointer"
                    >
                      Import More Serials
                    </button>
                    <button
                      type="button"
                      onClick={() => setIsImportModalOpen(false)}
                      className="px-5 py-2 bg-slate-900 hover:bg-slate-800 text-white font-semibold text-xs rounded-xl shadow-sm transition-colors cursor-pointer"
                    >
                      Done
                    </button>
                  </div>
                </div>
              ) : (
                /* Import Input Form */
                <div className="space-y-5">
                  {importModalError && (
                    <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 text-xs font-medium flex items-center gap-2">
                      <AlertCircle size={15} className="text-rose-600 shrink-0" />
                      <span>{importModalError}</span>
                    </div>
                  )}

                  {/* 1. Target Status Selector */}
                  <div className="space-y-2">
                    <label className="block text-xs font-bold text-slate-700">
                      Record Serial Numbers As: *
                    </label>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                      {[
                        { id: "available", label: "In Stock", desc: "Adds to live warehouse stock", color: "emerald" },
                        { id: "dispatched", label: "Dispatched", desc: "Recorded in history as sold", color: "indigo" },
                        { id: "returned", label: "Returned", desc: "Customer/shop return", color: "amber" },
                        { id: "damaged", label: "Damaged", desc: "Faulty / quarantined", color: "rose" },
                      ].map((item) => {
                        const isSel = importTargetStatus === item.id;
                        return (
                          <button
                            key={item.id}
                            type="button"
                            onClick={() => setImportTargetStatus(item.id as any)}
                            className={`p-3 rounded-xl border text-left transition-all cursor-pointer ${
                              isSel 
                                ? "border-indigo-600 bg-indigo-50/70 ring-1 ring-indigo-600 shadow-xs" 
                                : "border-slate-200 bg-white hover:bg-slate-50"
                            }`}
                          >
                            <div className="flex items-center justify-between">
                              <span className={`text-xs font-bold ${isSel ? "text-indigo-900" : "text-slate-800"}`}>
                                {item.label}
                              </span>
                              {isSel && <CheckCircle2 size={13} className="text-indigo-600" />}
                            </div>
                            <span className="text-[10px] text-slate-500 block mt-1 leading-tight">{item.desc}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  {/* 2. Dual Serial Unit Type (if AC) */}
                  {importProduct.has_dual_serial && (
                    <div className="space-y-1.5">
                      <label className="block text-xs font-bold text-slate-700">
                        Unit Type (Dual Serial AC Model):
                      </label>
                      <div className="flex items-center gap-2">
                        {[
                          { id: "auto", label: "Auto / Single" },
                          { id: "indoor", label: "Indoor Unit (IDU)" },
                          { id: "outdoor", label: "Outdoor Unit (ODU)" },
                        ].map((u) => (
                          <button
                            key={u.id}
                            type="button"
                            onClick={() => setImportUnitType(u.id as any)}
                            className={`px-3 py-1.5 rounded-lg text-xs font-semibold border cursor-pointer transition-all ${
                              importUnitType === u.id
                                ? "bg-slate-900 text-white border-slate-900"
                                : "bg-white text-slate-600 border-slate-200 hover:bg-slate-50"
                            }`}
                          >
                            {u.label}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* 3. Reference Note / Batch */}
                  <div className="space-y-1">
                    <label className="block text-xs font-bold text-slate-700">
                      Import Reference / Note (Optional):
                    </label>
                    <input
                      type="text"
                      placeholder="e.g. LEGACY_MIGRATION, INVOICE_2023, BATCH_1"
                      value={importBatchRef}
                      onChange={(e) => setImportBatchRef(e.target.value)}
                      className="w-full px-3 py-2 text-xs border border-slate-200 rounded-xl focus:outline-none focus:ring-1 focus:ring-indigo-600 focus:border-indigo-600 text-slate-800"
                    />
                  </div>

                  {/* 4. Serial Numbers Textarea with Live Count and File Upload */}
                  <div className="space-y-2">
                    <div className="flex items-center justify-between">
                      <label className="block text-xs font-bold text-slate-700">
                        Serial Numbers: *
                      </label>
                      <div className="flex items-center gap-3">
                        <span className="text-[11px] font-semibold text-indigo-700 bg-indigo-50 border border-indigo-200 px-2 py-0.5 rounded-full">
                          {parsedImportSerials.length} serial{parsedImportSerials.length === 1 ? "" : "s"} detected
                        </span>
                        
                        {/* Hidden file input */}
                        <input
                          type="file"
                          ref={importFileInputRef}
                          onChange={handleImportFileUpload}
                          accept=".xlsx,.xls,.csv"
                          className="hidden"
                        />
                        <button
                          type="button"
                          onClick={() => importFileInputRef.current?.click()}
                          className="text-[11px] font-semibold text-indigo-600 hover:text-indigo-800 flex items-center gap-1 cursor-pointer"
                        >
                          <Upload size={12} />
                          <span>Upload File (.xlsx / .csv)</span>
                        </button>
                      </div>
                    </div>

                    <textarea
                      rows={6}
                      placeholder="Paste serial numbers here (one per line, or separated by commas)..."
                      value={importSerialsText}
                      onChange={(e) => setImportSerialsText(e.target.value)}
                      className="w-full p-3 font-mono text-xs border border-slate-200 rounded-xl focus:outline-none focus:ring-1 focus:ring-indigo-600 focus:border-indigo-600 text-slate-800 placeholder-slate-400"
                    />
                    <p className="text-[11px] text-slate-400">
                      Duplicates within the pasted text are automatically deduplicated. Serials will be converted to uppercase.
                    </p>
                  </div>

                  {/* 5. Skip Existing Checkbox */}
                  <div className="flex items-center gap-2 pt-1">
                    <input
                      type="checkbox"
                      id="skipExistingCheckbox"
                      checked={importSkipExisting}
                      onChange={(e) => setImportSkipExisting(e.target.checked)}
                      className="w-4 h-4 text-indigo-600 border-slate-300 rounded focus:ring-indigo-500 cursor-pointer"
                    />
                    <label htmlFor="skipExistingCheckbox" className="text-xs text-slate-700 cursor-pointer font-medium select-none">
                      Skip serial numbers that already exist in database (recommended)
                    </label>
                  </div>
                </div>
              )}
            </div>

            {/* Modal Footer */}
            {!importSuccessResult && (
              <div className="p-4 border-t border-slate-200 bg-slate-50 flex items-center justify-between gap-3 shrink-0">
                <button
                  type="button"
                  onClick={() => setIsImportModalOpen(false)}
                  disabled={importSubmitting}
                  className="px-4 py-2 text-xs font-medium text-slate-600 hover:bg-slate-200 rounded-xl transition-colors cursor-pointer"
                >
                  Cancel
                </button>

                <button
                  type="button"
                  onClick={handleExecuteImport}
                  disabled={importSubmitting || parsedImportSerials.length === 0}
                  className="px-5 py-2 text-xs font-semibold text-white bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 disabled:cursor-not-allowed rounded-xl shadow-sm transition-colors cursor-pointer flex items-center gap-2"
                >
                  {importSubmitting ? (
                    <>
                      <div className="w-3.5 h-3.5 border-2 border-white border-t-transparent rounded-full animate-spin" />
                      <span>Recording Serials...</span>
                    </>
                  ) : (
                    <>
                      <UploadCloud size={14} />
                      <span>
                        Import {parsedImportSerials.length > 0 ? `${parsedImportSerials.length} ` : ""}Serials as {importTargetStatus.toUpperCase()}
                      </span>
                    </>
                  )}
                </button>
              </div>
            )}

          </div>
        </div>
      )}

    </div>
  );
};
export default StockPage;