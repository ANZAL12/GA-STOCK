import React, { useEffect, useRef, useState, useMemo } from "react";
import { apiRequest } from "../api/client";
import { apiCache } from "../api/cache";
import { useWebSocket } from "../api/useWebSocket";
import { useAuth } from "../context/AuthContext";
import type {
  BillListItem,
  BillListResponse,
  BillDetail,
  Shop,
  CancelBillResponse,
  UpdateOutwardLineResponse,
  DeleteOutwardLineResponse,
  UpdateBillResponse,
  DeleteBillResponse,
} from "../types";
import { generateBillPdf, printBillPdf } from "../utils/generateBillPdf";
import {
  Receipt,
  Search,
  FileDown,
  Printer,
  Calendar,
  Store,
  Eye,
  X,
  Layers,
  CheckCircle2,
  RotateCcw,
  Truck,
  Hash,
  Ban,
  AlertTriangle,
  AlertCircle,
  Pencil,
  Check,
  Trash2,
  MapPin,
  Phone,
  User,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
} from "lucide-react";

export const BillsPage: React.FC = () => {
  const { isAdmin } = useAuth();
  const pageSize = 50;
  const initialCacheKey = `/outward/bills/paginated?limit=${pageSize}&offset=0`;
  const initialBillsCache = apiCache.get<BillListResponse>(initialCacheKey);
  const [bills, setBills] = useState<BillListItem[]>(() => initialBillsCache?.items || []);
  const [shops, setShops] = useState<Shop[]>(() => apiCache.get<Shop[]>("/shops?active_only=false") || []);
  const [loading, setLoading] = useState(() => !apiCache.hasValid(initialCacheKey));
  const [fetchError, setFetchError] = useState<string | null>(null);

  // Filters & Pagination
  const [search, setSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [selectedShopId, setSelectedShopId] = useState<string>("");
  const [selectedDate, setSelectedDate] = useState<string>("");
  const [statusFilter, setStatusFilter] = useState<"all" | "active" | "cancelled">("all");
  const [currentPage, setCurrentPage] = useState<number>(1);
  const [jumpPageInput, setJumpPageInput] = useState<string>("");
  const [totalCounts, setTotalCounts] = useState(() => ({
    total: initialBillsCache?.total || 0,
    all: initialBillsCache?.total_all ?? initialBillsCache?.total ?? 0,
    active: initialBillsCache?.total_active ?? 0,
    cancelled: initialBillsCache?.total_cancelled ?? 0,
  }));

  // Table Top Anchor & Request Tracking
  const tableTopRef = useRef<HTMLDivElement>(null);
  const isPageChangingRef = useRef(false);
  const fetchSeqRef = useRef(0);

  // Detailed Modal State
  const [selectedBill, setSelectedBill] = useState<BillDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [serialSearch, setSerialSearch] = useState("");
  const [downloadingPdf, setDownloadingPdf] = useState(false);
  const [printingPdf, setPrintingPdf] = useState(false);

  // Cancellation State (Admin Only)
  const [billToCancel, setBillToCancel] = useState<{
    bill_number: string;
    total_units: number;
    shop_name?: string;
  } | null>(null);
  const [cancelReason, setCancelReason] = useState("");
  const [isCancelling, setIsCancelling] = useState(false);
  const [cancelModalError, setCancelModalError] = useState<string | null>(null);
  const [actionSuccessNotice, setActionSuccessNotice] = useState<string | null>(null);

  // Line Serial Edit & Delete State (Admin Only)
  const [editingLineId, setEditingLineId] = useState<string | null>(null);
  const [editingSerialText, setEditingSerialText] = useState("");
  const [isSavingLine, setIsSavingLine] = useState(false);
  const [lineEditError, setLineEditError] = useState<string | null>(null);
  const [modalNotice, setModalNotice] = useState<string | null>(null);

  const [lineToDelete, setLineToDelete] = useState<{
    line_id: string;
    serial_text: string;
    is_matched: boolean;
    model: string;
  } | null>(null);
  const [isDeletingLine, setIsDeletingLine] = useState(false);
  const [deleteLineError, setDeleteLineError] = useState<string | null>(null);

  // Settings-controlled toggle: Allow Bill Edit & Deletion
  const [allowBillModifications, setAllowBillModifications] = useState<boolean>(() => {
    return localStorage.getItem("feature_allow_bill_delete_update") === "true";
  });

  useEffect(() => {
    const handleStorageChange = () => {
      setAllowBillModifications(localStorage.getItem("feature_allow_bill_delete_update") === "true");
    };
    window.addEventListener("storage", handleStorageChange);
    window.addEventListener("focus", handleStorageChange);
    return () => {
      window.removeEventListener("storage", handleStorageChange);
      window.removeEventListener("focus", handleStorageChange);
    };
  }, []);

  // Bill Permanent Deletion State (Admin Only)
  const [billToDelete, setBillToDelete] = useState<{
    bill_number: string;
    total_units: number;
    shop_name?: string;
    is_cancelled?: boolean;
  } | null>(null);
  const [isDeletingBill, setIsDeletingBill] = useState(false);
  const [deleteBillError, setDeleteBillError] = useState<string | null>(null);

  // Bill Metadata Edit/Update State (Admin Only)
  const [billToEdit, setBillToEdit] = useState<{
    bill_number: string;
    vehicle_number: string;
    transporter_name: string;
    delivery_note: string;
    destination: string;
    remarks: string;
    transaction_date: string;
  } | null>(null);
  const [isUpdatingBill, setIsUpdatingBill] = useState(false);
  const [updateBillError, setUpdateBillError] = useState<string | null>(null);

  const fetchShops = async (force: boolean | unknown = false) => {
    try {
      const data = await apiRequest<Shop[]>("/shops?active_only=false", { forceRefresh: force === true });
      setShops(data);
    } catch (e) {
      console.error("Failed to load shops", e);
    }
  };

  const fetchBills = async (
    page = currentPage,
    status = statusFilter,
    query = debouncedSearch,
    shopId = selectedShopId,
    dateStr = selectedDate,
    force = false
  ) => {
    const seq = ++fetchSeqRef.current;
    const params = new URLSearchParams();
    if (query.trim()) params.append("search", query.trim());
    if (shopId) params.append("shop_id", shopId);
    if (dateStr) {
      params.append("date_from", dateStr);
      params.append("date_to", dateStr);
    }
    if (status && status !== "all") {
      params.append("status", status);
    }
    params.append("limit", String(pageSize));
    params.append("offset", String((page - 1) * pageSize));

    const endpoint = `/outward/bills/paginated?${params.toString()}`;
    const hasCached = !force && apiCache.hasValid(endpoint);
    if (!hasCached) {
      setLoading(true);
    }
    setFetchError(null);
    try {
      const res = await apiRequest<BillListResponse>(endpoint, { forceRefresh: force });
      if (seq !== fetchSeqRef.current) return;

      const nextTotal = res.total || 0;
      const nextTotalPages = Math.max(1, Math.ceil(nextTotal / pageSize));
      if (page > nextTotalPages) {
        setCurrentPage(nextTotalPages);
        return;
      }

      setBills(res.items || []);
      setTotalCounts({
        total: nextTotal,
        all: res.total_all ?? nextTotal,
        active: res.total_active ?? 0,
        cancelled: res.total_cancelled ?? 0,
      });
    } catch (e: any) {
      if (seq !== fetchSeqRef.current) return;
      console.error("Failed to load bills", e);
      setFetchError(e.message || "Failed to load dispatch bills from server.");
    } finally {
      if (seq === fetchSeqRef.current) {
        setLoading(false);
      }
    }
  };

  useEffect(() => {
    fetchShops();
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
    fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate);
  }, [currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate]);

  // Smooth scroll back to top of table after new page data renders
  useEffect(() => {
    if (isPageChangingRef.current) {
      isPageChangingRef.current = false;
      requestAnimationFrame(() => {
        scrollToTableTop("smooth");
      });
    }
  }, [bills]);

  useWebSocket((event) => {
    if (event === "stock_updated") {
      fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true);
    }
  });

  const openBillDetail = async (billNumber: string, isCancelled?: boolean) => {
    setDetailLoading(true);
    setDetailError(null);
    setSerialSearch("");
    setEditingLineId(null);
    setEditingSerialText("");
    setLineEditError(null);
    setModalNotice(null);
    setLineToDelete(null);
    setDeleteLineError(null);
    try {
      const q = isCancelled !== undefined ? `?cancelled=${isCancelled}` : "";
      const detail = await apiRequest<BillDetail>(`/outward/bills/${encodeURIComponent(billNumber)}${q}`);
      setSelectedBill(detail);
    } catch (err: any) {
      setDetailError(err.message || "Failed to load bill detail");
    } finally {
      setDetailLoading(false);
    }
  };

  const handleQuickDownloadPdf = async (e: React.MouseEvent, billNumber: string, isCancelled?: boolean) => {
    e.stopPropagation();
    try {
      const q = isCancelled !== undefined ? `?cancelled=${isCancelled}` : "";
      const detail = await apiRequest<BillDetail>(`/outward/bills/${encodeURIComponent(billNumber)}${q}`);
      generateBillPdf(detail);
    } catch (err: any) {
      alert("Error generating PDF: " + (err.message || "Unknown error"));
    }
  };

  const handleDownloadDetailPdf = () => {
    if (!selectedBill) return;
    setDownloadingPdf(true);
    try {
      generateBillPdf(selectedBill);
    } finally {
      setDownloadingPdf(false);
    }
  };

  const handleQuickPrintPdf = async (e: React.MouseEvent, billNumber: string, isCancelled?: boolean) => {
    e.stopPropagation();
    try {
      const q = isCancelled !== undefined ? `?cancelled=${isCancelled}` : "";
      const detail = await apiRequest<BillDetail>(`/outward/bills/${encodeURIComponent(billNumber)}${q}`);
      printBillPdf(detail);
    } catch (err: any) {
      alert("Error printing PDF: " + (err.message || "Unknown error"));
    }
  };

  const handlePrintDetailPdf = () => {
    if (!selectedBill) return;
    setPrintingPdf(true);
    try {
      printBillPdf(selectedBill);
    } finally {
      setPrintingPdf(false);
    }
  };

  // Paginated bills for current page (filtered server-side)
  const displayedBills = bills;
  const totalPages = Math.max(1, Math.ceil(totalCounts.total / pageSize));

  const scrollToTableTop = (behavior: ScrollBehavior = "smooth") => {
    if (tableTopRef.current) {
      tableTopRef.current.scrollIntoView({ behavior, block: "start" });
    } else {
      window.scrollTo({ top: 0, behavior });
    }
  };

  const handleStatusFilterChange = (nextStatus: "all" | "active" | "cancelled") => {
    setStatusFilter(nextStatus);
    setCurrentPage(1);
  };

  const handleShopFilterChange = (nextShopId: string) => {
    setSelectedShopId(nextShopId);
    setCurrentPage(1);
  };

  const handleDateFilterChange = (nextDate: string) => {
    setSelectedDate(nextDate);
    setCurrentPage(1);
  };

  const handlePageChange = (newPage: number) => {
    const target = Math.max(1, Math.min(newPage, totalPages));
    if (target !== currentPage) {
      isPageChangingRef.current = true;
      setCurrentPage(target);
      scrollToTableTop("smooth");
    }
  };

  const handleJumpSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const p = parseInt(jumpPageInput.trim(), 10);
    if (!isNaN(p) && p >= 1 && p <= totalPages) {
      handlePageChange(p);
      setJumpPageInput("");
    }
  };

  const getPageNumbers = () => {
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

  const handleExecuteCancel = async () => {
    if (!billToCancel) return;
    setIsCancelling(true);
    setCancelModalError(null);
    try {
      const res = await apiRequest<CancelBillResponse>(
        `/outward/bills/${encodeURIComponent(billToCancel.bill_number)}/cancel`,
        {
          method: "POST",
          body: JSON.stringify({ reason: cancelReason.trim() || undefined }),
        }
      );
      setActionSuccessNotice(res.message);
      setBillToCancel(null);
      setCancelReason("");
      if (selectedBill && selectedBill.bill_number === billToCancel.bill_number) {
        await openBillDetail(selectedBill.bill_number);
      }
      await fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true);
    } catch (err: any) {
      setCancelModalError(err.message || "Failed to cancel bill");
    } finally {
      setIsCancelling(false);
    }
  };

  const handleStartEditLine = (lineId: string, currentSerial: string) => {
    setEditingLineId(lineId);
    setEditingSerialText(currentSerial);
    setLineEditError(null);
  };

  const handleCancelEditLine = () => {
    setEditingLineId(null);
    setEditingSerialText("");
    setLineEditError(null);
  };

  const handleSaveEditLine = async (lineId: string) => {
    const trimmed = editingSerialText.trim().toUpperCase();
    if (!trimmed) {
      setLineEditError("Serial number cannot be blank");
      return;
    }
    setIsSavingLine(true);
    setLineEditError(null);
    try {
      const res = await apiRequest<UpdateOutwardLineResponse>(
        `/outward/lines/${lineId}`,
        {
          method: "PATCH",
          body: JSON.stringify({ new_serial_number: trimmed }),
        }
      );
      setModalNotice(res.message);
      setActionSuccessNotice(res.message);
      setEditingLineId(null);
      setEditingSerialText("");

      // Refresh selected bill details
      if (selectedBill) {
        await openBillDetail(selectedBill.bill_number, selectedBill.is_cancelled);
      }
      await fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true);
    } catch (err: any) {
      setLineEditError(err.message || "Failed to update serial number");
    } finally {
      setIsSavingLine(false);
    }
  };

  const handleExecuteDeleteLine = async () => {
    if (!lineToDelete) return;
    setIsDeletingLine(true);
    setDeleteLineError(null);
    try {
      const res = await apiRequest<DeleteOutwardLineResponse>(
        `/outward/lines/${lineToDelete.line_id}`,
        { method: "DELETE" }
      );
      setModalNotice(res.message);
      setActionSuccessNotice(res.message);
      setLineToDelete(null);

      // Refresh selected bill details
      if (selectedBill) {
        await openBillDetail(selectedBill.bill_number, selectedBill.is_cancelled);
      }
      await fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true);
    } catch (err: any) {
      setDeleteLineError(err.message || "Failed to delete serial number");
    } finally {
      setIsDeletingLine(false);
    }
  };

  const handleExecuteDeleteBill = async () => {
    if (!billToDelete) return;
    setIsDeletingBill(true);
    setDeleteBillError(null);
    try {
      const res = await apiRequest<DeleteBillResponse>(
        `/outward/bills/${encodeURIComponent(billToDelete.bill_number)}`,
        { method: "DELETE" }
      );
      setActionSuccessNotice(res.message);
      setBillToDelete(null);
      if (selectedBill && selectedBill.bill_number === billToDelete.bill_number) {
        setSelectedBill(null);
      }
      await fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true);
    } catch (err: any) {
      setDeleteBillError(err.message || "Failed to delete bill");
    } finally {
      setIsDeletingBill(false);
    }
  };

  const handleExecuteUpdateBill = async () => {
    if (!billToEdit) return;
    setIsUpdatingBill(true);
    setUpdateBillError(null);
    try {
      const res = await apiRequest<UpdateBillResponse>(
        `/outward/bills/${encodeURIComponent(billToEdit.bill_number)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            vehicle_number: billToEdit.vehicle_number.trim() || null,
            transporter_name: billToEdit.transporter_name.trim() || null,
            delivery_note: billToEdit.delivery_note.trim() || null,
            destination: billToEdit.destination.trim() || null,
            remarks: billToEdit.remarks.trim() || null,
            transaction_date: billToEdit.transaction_date.trim() || null,
          }),
        }
      );
      setActionSuccessNotice(res.message);
      const updatedNo = billToEdit.bill_number;
      setBillToEdit(null);
      if (selectedBill && selectedBill.bill_number === updatedNo) {
        await openBillDetail(updatedNo, selectedBill.is_cancelled);
      }
      await fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true);
    } catch (err: any) {
      setUpdateBillError(err.message || "Failed to update bill details");
    } finally {
      setIsUpdatingBill(false);
    }
  };

  // Filtered serials in detail modal
  const filteredSerials = useMemo(() => {
    if (!selectedBill) return [];
    const list: Array<{
      line_id: string;
      batch_id: string;
      product_id: string;
      serial_text: string;
      model: string;
      brand: string;
      unit_type?: string | null;
      status_label: string;
      is_flagged: boolean;
      flag_reason?: string | null;
    }> = [];

    for (const b of selectedBill.batches) {
      for (const l of b.lines) {
        list.push({
          line_id: l.id,
          batch_id: b.batch_id,
          product_id: b.product_id,
          serial_text: l.serial_text,
          model: b.model,
          brand: b.brand,
          unit_type: l.unit_type,
          status_label: l.status_label,
          is_flagged: l.is_flagged_for_review,
          flag_reason: l.flag_reason,
        });
      }
    }

    if (!serialSearch.trim()) return list;
    const q = serialSearch.trim().toLowerCase();
    return list.filter(
      (s) =>
        s.serial_text.toLowerCase().includes(q) ||
        s.model.toLowerCase().includes(q) ||
        s.brand.toLowerCase().includes(q) ||
        (s.unit_type && s.unit_type.toLowerCase().includes(q))
    );
  }, [selectedBill, serialSearch]);

  return (
    <div className="space-y-6">
      {/* 1. Page Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <div className="flex items-center gap-2">
            <span className="p-2 rounded-xl bg-[#EEF2FF] text-[#3C3489]">
              <Receipt size={22} />
            </span>
            <h1 className="text-2xl font-bold text-slate-900 tracking-tight">
              Dispatch Bills & Invoices
            </h1>
          </div>
          <p className="text-sm text-slate-500 mt-1">
            Track, inspect, and export outward dispatch batches grouped by Bill / Invoice number.
          </p>
        </div>

        <div className="flex items-center gap-2 self-start sm:self-auto">
          <button
            onClick={() => fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true)}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold text-slate-700 bg-white border border-slate-200 hover:bg-slate-50 shadow-xs transition-colors"
          >
            <RotateCcw size={14} className={loading ? "animate-spin" : ""} />
            Refresh
          </button>
        </div>
      </div>

      {/* Action Success Toast Banner */}
      {actionSuccessNotice && (
        <div className="bg-emerald-50 border border-emerald-200 text-emerald-800 p-4 rounded-2xl flex items-center justify-between shadow-xs animate-in fade-in">
          <div className="flex items-center gap-2.5">
            <CheckCircle2 size={18} className="text-emerald-600 shrink-0" />
            <span className="text-xs font-semibold">{actionSuccessNotice}</span>
          </div>
          <button
            onClick={() => setActionSuccessNotice(null)}
            className="text-emerald-600 hover:text-emerald-800 p-1 rounded-lg"
          >
            <X size={16} />
          </button>
        </div>
      )}

      {/* 2. Status Filter Tabs */}
      <div className="flex items-center gap-1.5 p-1 bg-slate-100 rounded-xl w-fit">
        <button
          type="button"
          onClick={() => handleStatusFilterChange("all")}
          className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
            statusFilter === "all"
              ? "bg-white text-slate-900 shadow-xs"
              : "text-slate-600 hover:text-slate-900"
          }`}
        >
          All Bills ({totalCounts.all.toLocaleString()})
        </button>
        <button
          type="button"
          onClick={() => handleStatusFilterChange("active")}
          className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
            statusFilter === "active"
              ? "bg-white text-emerald-700 shadow-xs"
              : "text-slate-600 hover:text-slate-900"
          }`}
        >
          Active ({totalCounts.active.toLocaleString()})
        </button>
        <button
          type="button"
          onClick={() => handleStatusFilterChange("cancelled")}
          className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
            statusFilter === "cancelled"
              ? "bg-white text-rose-700 shadow-xs"
              : "text-slate-600 hover:text-slate-900"
          }`}
        >
          Cancelled ({totalCounts.cancelled.toLocaleString()})
        </button>
      </div>

      {/* 3. Search and Filters */}
      <div className="bg-white p-4 rounded-2xl border border-slate-200 shadow-xs space-y-3">
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-12 gap-3 items-center">
          {/* Text Search */}
          <div className="relative lg:col-span-5">
            <Search size={15} className="absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-400" />
            <input
              type="text"
              placeholder="Search Bill No, Shop, Ref..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="w-full pl-9 pr-3 py-2 text-xs rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50"
            />
          </div>

          {/* Shop Filter */}
          <div className="relative lg:col-span-4">
            <Store size={15} className="absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-400 pointer-events-none" />
            <select
              value={selectedShopId}
              onChange={(e) => handleShopFilterChange(e.target.value)}
              className="w-full pl-9 pr-3 py-2 text-xs rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50 appearance-none text-slate-700"
            >
              <option value="">All Shops / Dealers</option>
              {shops.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}{s.city ? ` (${s.city})` : ""}
                </option>
              ))}
            </select>
          </div>

          {/* Single Date Filter with Today Quick Button */}
          <div className="flex items-center gap-2 lg:col-span-3">
            <div className="relative flex-1">
              <Calendar size={15} className="absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-400 pointer-events-none" />
              <input
                type="date"
                title="Filter by date"
                value={selectedDate}
                onChange={(e) => handleDateFilterChange(e.target.value)}
                className="w-full pl-9 pr-3 py-2 text-xs rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50 text-slate-700"
              />
            </div>

            <button
              type="button"
              onClick={() => {
                const todayStr = new Date().toISOString().split("T")[0];
                handleDateFilterChange(todayStr);
              }}
              title="Show today's bills"
              className={`px-3 py-2 text-xs font-semibold rounded-xl border transition-colors shrink-0 ${
                selectedDate === new Date().toISOString().split("T")[0]
                  ? "bg-[#3C3489] text-white border-[#3C3489]"
                  : "bg-white text-slate-700 border-slate-200 hover:bg-slate-50"
              }`}
            >
              Today
            </button>
          </div>
        </div>

        {(search || selectedShopId || selectedDate) && (
          <div className="flex items-center gap-2 pt-1 border-t border-slate-100 flex-wrap">
            <span className="text-[11px] font-semibold text-slate-500">Active Filters:</span>
            {selectedDate && (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] bg-slate-100 text-slate-700 font-medium">
                Date: {selectedDate}
                <button
                  type="button"
                  onClick={() => handleDateFilterChange("")}
                  className="hover:text-rose-600 ml-0.5 cursor-pointer"
                >
                  <X size={12} />
                </button>
              </span>
            )}
            <button
              type="button"
              onClick={() => {
                setSearch("");
                setDebouncedSearch("");
                setSelectedShopId("");
                setSelectedDate("");
                setCurrentPage(1);
              }}
              className="text-[11px] text-rose-600 hover:underline font-medium cursor-pointer"
            >
              Reset all filters
            </button>
          </div>
        )}
      </div>

      {/* 4. Bills Table */}
      <div
        ref={tableTopRef}
        className="relative bg-white rounded-2xl border border-slate-200 shadow-xs overflow-hidden scroll-mt-20"
      >
        {loading && displayedBills.length > 0 && (
          <div className="absolute inset-0 z-10 bg-white/60 backdrop-blur-[1px] flex items-center justify-center">
            <div className="px-4 py-2 rounded-xl bg-white border border-slate-200 shadow-md flex items-center gap-2 text-xs font-semibold text-slate-700">
              <div className="w-4 h-4 border-2 border-[#3C3489] border-t-transparent rounded-full animate-spin" />
              <span>Loading page {currentPage}...</span>
            </div>
          </div>
        )}
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50/80 border-b border-slate-200 text-slate-600 font-semibold uppercase tracking-wider text-[10px]">
              <tr>
                <th className="py-3 px-4">Bill Number</th>
                <th className="py-3 px-4">Status</th>
                <th className="py-3 px-4">Date</th>
                <th className="py-3 px-4">Consignee / Shop</th>
                <th className="py-3 px-4">Dispatched Units & Models</th>
                <th className="py-3 px-4">Dispatched By</th>
                <th className="py-3 px-4">Vehicle / Ref</th>
                <th className="py-3 px-4 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 text-slate-700">
              {loading && displayedBills.length === 0 ? (
                <tr>
                  <td colSpan={8} className="text-center py-12 text-slate-400">
                    <div className="flex flex-col items-center gap-2">
                      <div className="w-6 h-6 border-2 border-[#3C3489] border-t-transparent rounded-full animate-spin" />
                      <span>Loading bills...</span>
                    </div>
                  </td>
                </tr>
              ) : fetchError ? (
                <tr>
                  <td colSpan={8} className="text-center py-12">
                    <div className="flex flex-col items-center gap-2.5 text-rose-600">
                      <AlertCircle size={26} className="text-rose-500" />
                      <p className="font-semibold text-xs text-rose-800">{fetchError}</p>
                      <button
                        type="button"
                        onClick={() => fetchBills(currentPage, statusFilter, debouncedSearch, selectedShopId, selectedDate, true)}
                        className="mt-1 px-3 py-1.5 rounded-xl text-xs font-semibold bg-[#3C3489] text-white hover:bg-[#302970] cursor-pointer shadow-xs"
                      >
                        Retry Loading Bills
                      </button>
                    </div>
                  </td>
                </tr>
              ) : displayedBills.length === 0 ? (
                <tr>
                  <td colSpan={8} className="text-center py-14 text-slate-400">
                    <div className="flex flex-col items-center gap-2">
                      <Receipt size={32} className="opacity-30 text-[#3C3489]" />
                      <p className="font-semibold text-slate-600">No dispatch bills found</p>
                      <p className="text-[11px] text-slate-400">
                        {statusFilter === "all"
                          ? "When outward dispatches are submitted with a bill number, they will appear here."
                          : `No ${statusFilter} bills match your current filters.`}
                      </p>
                    </div>
                  </td>
                </tr>
              ) : (
                displayedBills.map((bill) => (
                  <tr
                    key={`${bill.bill_number}_${bill.is_cancelled ? "cancelled" : "active"}_${bill.created_at}`}
                    onClick={() => openBillDetail(bill.bill_number, bill.is_cancelled)}
                    className="hover:bg-slate-50/80 cursor-pointer transition-colors"
                  >
                    {/* Bill Number Badge */}
                    <td className="py-3 px-4">
                      <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-bold bg-[#EEF2FF] text-[#3C3489] border border-[#C7D2FE]">
                        <Hash size={12} className="opacity-70" />
                        {bill.bill_number}
                      </span>
                    </td>

                    {/* Status Badge */}
                    <td className="py-3 px-4 whitespace-nowrap">
                      {bill.is_cancelled ? (
                        <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-rose-50 text-rose-700 border border-rose-200">
                          <Ban size={10} className="text-rose-600" />
                          CANCELLED
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-emerald-50 text-emerald-700 border border-emerald-200">
                          <CheckCircle2 size={10} className="text-emerald-600" />
                          ACTIVE
                        </span>
                      )}
                    </td>

                    {/* Date */}
                    <td className="py-3 px-4 font-medium text-slate-800 whitespace-nowrap">
                      {bill.transaction_date}
                    </td>

                    {/* Shop */}
                    <td className="py-3 px-4">
                      <div>
                        <span className="font-semibold text-slate-900 block leading-tight">{bill.shop_name}</span>
                        <div className="flex flex-wrap items-center gap-1.5 mt-0.5">
                          {bill.shop_city && <span className="text-[11px] text-slate-400 font-medium">{bill.shop_city}</span>}
                          {bill.shop_gstin && (
                            <span className="text-[9px] font-mono font-semibold px-1 py-0.5 bg-slate-100 text-slate-600 rounded border border-slate-200">
                              GSTIN: {bill.shop_gstin}
                            </span>
                          )}
                        </div>
                      </div>
                    </td>

                    {/* Models & Quantities */}
                    <td className="py-3 px-4">
                      <div className="space-y-1">
                        <span
                          className={`inline-block px-2 py-0.5 rounded text-[11px] font-bold border ${
                            bill.is_cancelled
                              ? "bg-slate-100 text-slate-600 border-slate-200 line-through"
                              : "bg-emerald-50 text-emerald-700 border-emerald-200"
                          }`}
                        >
                          {bill.total_units} unit{bill.total_units > 1 ? "s" : ""} ({bill.total_batches} model
                          {bill.total_batches > 1 ? "s" : ""})
                        </span>
                        <p className="text-[11px] text-slate-500 line-clamp-1">
                          {bill.models_summary.join(" • ")}
                        </p>
                      </div>
                    </td>

                    {/* Dispatched By */}
                    <td className="py-3 px-4 text-slate-600 font-medium whitespace-nowrap">
                      {bill.dispatched_by_name}
                    </td>

                    {/* Delivery Reference */}
                    <td className="py-3 px-4 text-slate-500 text-[11px] whitespace-nowrap">
                      {bill.vehicle_number ||
                      (bill.delivery_reference &&
                        !bill.delivery_reference.toLowerCase().startsWith("tally:") &&
                        bill.delivery_reference.toLowerCase() !== bill.bill_number.toLowerCase()) ? (
                        <div className="space-y-0.5">
                          <span className="inline-flex items-center gap-1 font-mono text-slate-700 font-medium">
                            <Truck size={12} className="text-slate-400" />
                            {bill.vehicle_number || bill.delivery_reference}
                          </span>
                          {bill.transporter_name && (
                            <span className="block text-[10px] text-slate-400 font-normal">
                              {bill.transporter_name}
                            </span>
                          )}
                        </div>
                      ) : (
                        <span className="text-slate-300">-</span>
                      )}
                    </td>

                    {/* Actions */}
                    <td className="py-3 px-4 text-right whitespace-nowrap">
                      <div className="inline-flex items-center gap-1.5">
                        <button
                          onClick={(e) => {
                            e.stopPropagation();
                            openBillDetail(bill.bill_number, bill.is_cancelled);
                          }}
                          title="View Bill Details"
                          className="p-1.5 rounded-lg text-slate-500 hover:text-[#3C3489] hover:bg-[#EEF2FF] transition-colors"
                        >
                          <Eye size={15} />
                        </button>

                        <button
                          onClick={(e) => handleQuickPrintPdf(e, bill.bill_number, bill.is_cancelled)}
                          title="Print Bill Directly (Tally Format)"
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] font-semibold text-slate-700 bg-white border border-slate-300 hover:bg-slate-100 hover:text-slate-900 transition-colors shadow-xs"
                        >
                          <Printer size={13} className="text-slate-600" />
                          Print
                        </button>

                        <button
                          onClick={(e) => handleQuickDownloadPdf(e, bill.bill_number, bill.is_cancelled)}
                          title="Download PDF Delivery Challan"
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] font-semibold text-white bg-[#3C3489] hover:bg-[#2E286B] transition-colors shadow-xs"
                        >
                          <FileDown size={13} />
                          PDF
                        </button>

                        {/* Admin Cancel & Delete Buttons (Gated by allowBillModifications in Settings) */}
                        {isAdmin && allowBillModifications && (
                          <>
                            {bill.is_cancelled ? (
                              <span className="text-[10px] font-semibold text-rose-500 italic px-1">
                                Cancelled
                              </span>
                            ) : (
                              <button
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setBillToCancel(bill);
                                  setCancelReason("");
                                  setCancelModalError(null);
                                }}
                                title="Cancel Bill & Return Serials to Stock (Admin Only)"
                                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] font-semibold text-rose-700 bg-rose-50 hover:bg-rose-100 border border-rose-200 transition-colors shadow-xs cursor-pointer"
                              >
                                <Ban size={12} />
                                Cancel
                              </button>
                            )}

                            <button
                              onClick={(e) => {
                                e.stopPropagation();
                                setBillToDelete(bill);
                                setDeleteBillError(null);
                              }}
                              title="Permanently Delete Bill Record"
                              className="p-1 rounded-lg text-slate-400 hover:text-rose-600 hover:bg-rose-50 transition-colors cursor-pointer"
                            >
                              <Trash2 size={13} />
                            </button>
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        {/* Pagination Footer Bar */}
        {totalCounts.total > 0 && (
          <div className="px-5 py-3.5 bg-slate-50 border-t border-slate-200 flex flex-col md:flex-row items-center justify-between gap-4 select-none">
            {/* Left: Range and Total Counts */}
            <div className="flex items-center gap-2 text-xs text-slate-500">
              <span className="font-semibold text-slate-700">
                Showing {((currentPage - 1) * pageSize + 1).toLocaleString()} – {Math.min(currentPage * pageSize, totalCounts.total).toLocaleString()}
              </span>
              <span>of</span>
              <span className="font-bold text-slate-900">{totalCounts.total.toLocaleString()}</span>
              <span>bills</span>
            </div>

            {/* Center: Pagination Buttons */}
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
                {getPageNumbers().map((pg, idx) => {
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

            {/* Right: Quick jump to page */}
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
      </div>

      {/* Loading Overlay when fetching detail */}
      {detailLoading && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/30 backdrop-blur-xs">
          <div className="bg-white px-5 py-4 rounded-2xl shadow-xl flex items-center gap-3 border border-slate-200">
            <div className="w-5 h-5 border-2 border-[#3C3489] border-t-transparent rounded-full animate-spin" />
            <span className="text-xs font-semibold text-slate-700">Loading bill details...</span>
          </div>
        </div>
      )}

      {/* Error Toast */}
      {detailError && (
        <div className="fixed bottom-4 right-4 z-50 bg-rose-600 text-white text-xs px-4 py-2.5 rounded-xl shadow-lg flex items-center gap-2">
          <span>{detailError}</span>
          <button onClick={() => setDetailError(null)} className="p-0.5 hover:bg-white/20 rounded cursor-pointer">
            <X size={14} />
          </button>
        </div>
      )}

      {/* 5. Detailed Modal when clicked */}
      {selectedBill && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-2 sm:p-4 md:p-6">
          <div
            className="fixed inset-0 bg-slate-900/60 backdrop-blur-xs transition-opacity"
            onClick={() => setSelectedBill(null)}
          />

          <div
            className="relative w-full max-w-4xl max-h-[92vh] flex flex-col bg-white rounded-2xl shadow-2xl border border-slate-200 overflow-hidden z-10 animate-in fade-in zoom-in-95 duration-150"
            onClick={(e) => e.stopPropagation()}
          >
            {/* Modal Header */}
            <div className="shrink-0 bg-[#1E1B4B] text-white px-5 sm:px-6 py-4 flex items-start justify-between">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="px-2.5 py-0.5 rounded-md bg-white/20 text-white font-mono font-bold text-xs">
                      BILL #{selectedBill.bill_number}
                    </span>
                    {selectedBill.is_cancelled && (
                      <span className="px-2.5 py-0.5 rounded-md bg-rose-600 text-white font-bold text-xs flex items-center gap-1">
                        <Ban size={11} /> CANCELLED
                      </span>
                    )}
                    <span className="text-xs text-indigo-200 font-medium">
                      {selectedBill.transaction_date}
                    </span>
                  </div>
                  <h2 className="text-xl font-bold mt-1 tracking-tight text-white">
                    {selectedBill.shop_name}{selectedBill.shop_city ? ` (${selectedBill.shop_city})` : ""}
                  </h2>
                  <p className="text-xs text-indigo-200 mt-0.5">
                    Dispatched by {selectedBill.dispatched_by_name} • Ref:{" "}
                    {selectedBill.delivery_reference || "Direct / Local"}
                    {selectedBill.remarks ? ` • Remarks: ${selectedBill.remarks}` : ""}
                  </p>
                </div>

                <div className="flex items-center gap-2">
                  {isAdmin && allowBillModifications && (
                    <button
                      onClick={() => {
                        setBillToEdit({
                          bill_number: selectedBill.bill_number,
                          vehicle_number: selectedBill.vehicle_number || selectedBill.delivery_reference || "",
                          transporter_name: selectedBill.transporter_name || "",
                          delivery_note: selectedBill.delivery_note || "",
                          destination: selectedBill.destination || "",
                          remarks: selectedBill.remarks || "",
                          transaction_date: selectedBill.transaction_date || "",
                        });
                        setUpdateBillError(null);
                      }}
                      title="Edit Bill Details (Vehicle, Transporter, Remarks, Date)"
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-indigo-600 text-white text-xs font-bold hover:bg-indigo-700 transition-colors shadow-sm cursor-pointer"
                    >
                      <Pencil size={13} />
                      Edit Details
                    </button>
                  )}

                  <button
                    onClick={handlePrintDetailPdf}
                    disabled={printingPdf}
                    title="Direct Print Delivery Challan (Tally Format)"
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-white text-slate-900 text-xs font-bold hover:bg-slate-100 transition-colors shadow-sm"
                  >
                    <Printer size={14} className="text-slate-700" />
                    {printingPdf ? "Printing..." : "Print"}
                  </button>

                  <button
                    onClick={handleDownloadDetailPdf}
                    disabled={downloadingPdf}
                    title="Download PDF Delivery Challan"
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-white/20 text-white text-xs font-bold hover:bg-white/30 transition-colors shadow-sm"
                  >
                    <FileDown size={14} />
                    {downloadingPdf ? "Generating..." : "Download PDF"}
                  </button>

                  <button
                    onClick={() => setSelectedBill(null)}
                    className="p-1.5 rounded-lg text-white/70 hover:text-white hover:bg-white/10 transition-colors"
                  >
                    <X size={18} />
                  </button>
                </div>
              </div>

              {/* Modal Body */}
              <div className="relative flex-1 overflow-y-auto p-5 sm:p-6 space-y-6 min-h-0">
                {/* Cancelled Watermark in Modal */}
                {selectedBill.is_cancelled && (
                  <div className="pointer-events-none absolute inset-0 flex items-center justify-center overflow-hidden z-10 select-none">
                    <span className="text-rose-500/10 font-black text-6xl sm:text-8xl tracking-widest rotate-[-30deg] border-8 border-rose-500/10 rounded-3xl px-8 py-4">
                      CANCELLED
                    </span>
                  </div>
                )}
                {/* Cancelled Banner if applicable */}
                {selectedBill.is_cancelled && (
                  <div className="bg-rose-50 border border-rose-200 p-4 rounded-xl flex items-start gap-3 text-rose-900">
                    <AlertTriangle size={20} className="shrink-0 text-rose-600 mt-0.5" />
                    <div className="space-y-1">
                      <p className="font-bold text-xs uppercase tracking-wide text-rose-800">
                        This Bill Was Cancelled
                      </p>
                      <p className="text-xs text-rose-700">
                        Cancelled by <span className="font-semibold text-rose-900">{selectedBill.cancelled_by_name || "Admin"}</span>
                        {selectedBill.cancelled_at ? ` on ${new Date(selectedBill.cancelled_at).toLocaleString()}` : ""}.
                        Dispatched serial numbers remain in dispatched status until physically scanned as Return by godown staff.
                      </p>
                      {selectedBill.cancel_reason && (
                        <p className="text-xs text-rose-600 font-medium italic">
                          Reason: {selectedBill.cancel_reason}
                        </p>
                      )}
                    </div>
                  </div>
                )}
                {/* Notice banner in modal if any */}
                {modalNotice && (
                  <div className="bg-emerald-50 border border-emerald-200 p-3.5 rounded-xl flex items-center justify-between text-emerald-900 shadow-xs animate-in fade-in">
                    <div className="flex items-center gap-2">
                      <CheckCircle2 size={16} className="text-emerald-600 shrink-0" />
                      <span className="text-xs font-semibold">{modalNotice}</span>
                    </div>
                    <button
                      onClick={() => setModalNotice(null)}
                      className="p-1 hover:bg-emerald-100 rounded text-emerald-700 transition-colors cursor-pointer"
                    >
                      <X size={14} />
                    </button>
                  </div>
                )}

                {/* Consignee / Buyer & Transport Details */}
                <div className="bg-slate-50 border border-slate-200 rounded-xl p-4 grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
                  {/* Left: Consignee / Buyer */}
                  <div className="space-y-1.5 md:border-r md:pr-4 border-slate-200">
                    <div className="flex items-center gap-1.5 text-slate-500 font-bold uppercase tracking-wider text-[10px]">
                      <Store size={14} className="text-[#3C3489]" />
                      <span>Consignee / Buyer</span>
                    </div>
                    <div className="text-sm font-bold text-slate-900">{selectedBill.shop_name}</div>

                    {selectedBill.shop_gstin && (
                      <div className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-indigo-50 border border-indigo-200 text-indigo-700 font-mono font-semibold text-[11px]">
                        <span>GSTIN / UIN: {selectedBill.shop_gstin}</span>
                      </div>
                    )}

                    {selectedBill.shop_address && (
                      <div className="text-slate-600 flex items-start gap-1.5 mt-1">
                        <MapPin size={13} className="text-slate-400 shrink-0 mt-0.5" />
                        <span>{selectedBill.shop_address}</span>
                      </div>
                    )}

                    {(selectedBill.shop_city || selectedBill.shop_state || selectedBill.shop_pincode) && (
                      <div className="text-slate-500 text-[11px] pl-4">
                        {[selectedBill.shop_city, selectedBill.shop_state, selectedBill.shop_pincode].filter(Boolean).join(", ")}
                      </div>
                    )}

                    {(selectedBill.shop_phone || selectedBill.shop_contact_person) && (
                      <div className="text-slate-600 flex flex-wrap items-center gap-3 pt-0.5 text-[11px]">
                        {selectedBill.shop_contact_person && (
                          <span className="flex items-center gap-1">
                            <User size={12} className="text-slate-400" />
                            {selectedBill.shop_contact_person}
                          </span>
                        )}
                        {selectedBill.shop_phone && (
                          <span className="flex items-center gap-1">
                            <Phone size={12} className="text-slate-400" />
                            {selectedBill.shop_phone}
                          </span>
                        )}
                      </div>
                    )}
                  </div>

                  {/* Right: Transport & Dispatch Meta */}
                  <div className="space-y-1.5 border-t md:border-t-0 pt-3 md:pt-0 border-slate-200">
                    <div className="flex items-center gap-1.5 text-slate-500 font-bold uppercase tracking-wider text-[10px]">
                      <Truck size={14} className="text-[#3C3489]" />
                      <span>Transport & Dispatch</span>
                    </div>

                    <div className="grid grid-cols-2 gap-2 pt-0.5">
                      <div>
                        <span className="text-[10px] text-slate-400 font-medium block">Vehicle / Reg No.</span>
                        <p className="font-semibold text-slate-900">
                          {selectedBill.vehicle_number ||
                            (selectedBill.delivery_reference &&
                            !selectedBill.delivery_reference.toLowerCase().startsWith("tally:") &&
                            selectedBill.delivery_reference.toLowerCase() !== selectedBill.bill_number.toLowerCase()
                              ? selectedBill.delivery_reference
                              : "Direct / Local")}
                        </p>
                      </div>

                      <div>
                        <span className="text-[10px] text-slate-400 font-medium block">Transporter</span>
                        <p className="font-semibold text-slate-900">
                          {selectedBill.transporter_name || "—"}
                        </p>
                      </div>

                      <div>
                        <span className="text-[10px] text-slate-400 font-medium block">Delivery Note / LR</span>
                        <p className="font-semibold text-slate-900">
                          {selectedBill.delivery_note || "—"}
                        </p>
                      </div>

                      <div>
                        <span className="text-[10px] text-slate-400 font-medium block">Destination</span>
                        <p className="font-semibold text-slate-900">
                          {selectedBill.destination || selectedBill.shop_city || selectedBill.shop_name}
                        </p>
                      </div>
                    </div>

                    {selectedBill.remarks && (
                      <div className="pt-1.5 border-t border-slate-200 text-slate-600 text-[11px]">
                        <span className="font-medium text-slate-500">Remarks: </span>
                        {selectedBill.remarks}
                      </div>
                    )}
                  </div>
                </div>

                {/* 1. Summary Cards */}
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                  <div className="bg-slate-50 border border-slate-200 p-3 rounded-xl">
                    <span className="text-[10px] font-semibold uppercase text-slate-500">Total Units</span>
                    <p className="text-xl font-black text-slate-900 mt-0.5">{selectedBill.total_units}</p>
                  </div>
                  <div className="bg-slate-50 border border-slate-200 p-3 rounded-xl">
                    <span className="text-[10px] font-semibold uppercase text-slate-500">Models</span>
                    <p className="text-xl font-black text-slate-900 mt-0.5">{selectedBill.total_batches}</p>
                  </div>
                  <div className="bg-emerald-50 border border-emerald-200 p-3 rounded-xl">
                    <span className="text-[10px] font-semibold uppercase text-emerald-700">Matched Serials</span>
                    <p className="text-xl font-black text-emerald-800 mt-0.5">
                      {selectedBill.batches.reduce((acc, b) => acc + b.matched_count, 0)}
                    </p>
                  </div>
                  <div className="bg-amber-50 border border-amber-200 p-3 rounded-xl">
                    <span className="text-[10px] font-semibold uppercase text-amber-700">Recorded Only</span>
                    <p className="text-xl font-black text-amber-800 mt-0.5">
                      {selectedBill.batches.reduce((acc, b) => acc + b.unmatched_count, 0)}
                    </p>
                  </div>
                </div>

                {/* 2. Model Breakdown Table */}
                <div>
                  <h3 className="text-sm font-bold text-slate-900 mb-2 flex items-center gap-1.5">
                    <Layers size={16} className="text-[#3C3489]" />
                    Models in this Dispatch
                  </h3>
                  <div className="border border-slate-200 rounded-xl overflow-hidden">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-slate-50 text-slate-600 font-semibold uppercase text-[10px] border-b border-slate-200">
                        <tr>
                          <th className="py-2.5 px-3">Brand & Model</th>
                          <th className="py-2.5 px-3">Description</th>
                          <th className="py-2.5 px-3 text-center">Matched</th>
                          <th className="py-2.5 px-3 text-center">Recorded</th>
                          <th className="py-2.5 px-3 text-center">Flagged</th>
                          <th className="py-2.5 px-3 text-right">Quantity</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {selectedBill.batches.map((b) => (
                          <tr key={b.batch_id} className="hover:bg-slate-50/50">
                            <td className="py-2.5 px-3 font-bold text-slate-900">
                              {b.brand} {b.model}
                            </td>
                            <td className="py-2.5 px-3 text-slate-600">{b.product_name}</td>
                            <td className="py-2.5 px-3 text-center font-medium text-emerald-600">
                              {b.matched_count}
                            </td>
                            <td className="py-2.5 px-3 text-center font-medium text-slate-600">
                              {b.unmatched_count}
                            </td>
                            <td className="py-2.5 px-3 text-center font-medium text-amber-600">
                              {b.flagged_count}
                            </td>
                            <td className="py-2.5 px-3 text-right font-bold text-slate-900">
                              {b.quantity} unit{b.quantity > 1 ? "s" : ""}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>

                {/* 3. Scanned Serials List */}
                <div>
                  <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 mb-2">
                    <h3 className="text-sm font-bold text-slate-900 flex items-center gap-1.5">
                      <CheckCircle2 size={16} className="text-emerald-600" />
                      Scanned Serial Register ({filteredSerials.length} of {selectedBill.total_units})
                    </h3>
                    <div className="relative w-full sm:w-60">
                      <Search size={13} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400" />
                      <input
                        type="text"
                        placeholder="Search serial in this bill..."
                        value={serialSearch}
                        onChange={(e) => setSerialSearch(e.target.value)}
                        className="w-full pl-7 pr-3 py-1 text-xs rounded-lg border border-slate-200 focus:outline-none focus:ring-1 focus:ring-[#3C3489]"
                      />
                    </div>
                  </div>

                  <div className="border border-slate-200 rounded-xl overflow-hidden max-h-64 overflow-y-auto">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-slate-50 text-slate-600 font-semibold uppercase text-[10px] border-b border-slate-200 sticky top-0 z-10">
                        <tr>
                          <th className="py-2 px-3">#</th>
                          <th className="py-2 px-3">Model</th>
                          <th className="py-2 px-3">Serial Number</th>
                          <th className="py-2 px-3 text-center">Unit Type</th>
                          <th className="py-2 px-3 text-center">Verification</th>
                          {isAdmin && allowBillModifications && !selectedBill.is_cancelled && (
                            <th className="py-2 px-3 text-right">Action</th>
                          )}
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100 font-sans">
                        {filteredSerials.map((s, idx) => {
                          const isEditing = editingLineId === s.line_id;
                          return (
                            <tr key={s.line_id || s.serial_text + idx} className="hover:bg-slate-50/50">
                              <td className="py-2 px-3 text-slate-400 text-[10px]">{idx + 1}</td>
                              <td className="py-2 px-3 font-semibold text-slate-800">
                                {s.brand} {s.model}
                              </td>
                              <td className="py-2 px-3 font-mono font-bold text-slate-900">
                                {isEditing ? (
                                  <div>
                                    <div className="flex items-center gap-1.5">
                                      <input
                                        type="text"
                                        value={editingSerialText}
                                        onChange={(e) => setEditingSerialText(e.target.value.toUpperCase())}
                                        onKeyDown={(e) => {
                                          if (e.key === "Enter") handleSaveEditLine(s.line_id);
                                          if (e.key === "Escape") handleCancelEditLine();
                                        }}
                                        disabled={isSavingLine}
                                        className="px-2 py-1 text-xs font-mono font-bold uppercase rounded border border-indigo-400 bg-indigo-50/50 text-slate-900 focus:outline-none focus:ring-1 focus:ring-[#3C3489] w-48 shadow-xs"
                                        placeholder="Enter serial..."
                                        autoFocus
                                      />
                                      <button
                                        onClick={() => handleSaveEditLine(s.line_id)}
                                        disabled={isSavingLine}
                                        title="Save Serial"
                                        className="p-1 rounded bg-emerald-600 hover:bg-emerald-700 text-white shadow-xs transition-colors cursor-pointer"
                                      >
                                        <Check size={13} />
                                      </button>
                                      <button
                                        onClick={handleCancelEditLine}
                                        disabled={isSavingLine}
                                        title="Cancel"
                                        className="p-1 rounded bg-slate-200 hover:bg-slate-300 text-slate-700 transition-colors cursor-pointer"
                                      >
                                        <X size={13} />
                                      </button>
                                    </div>
                                    {lineEditError && (
                                      <p className="text-[10px] text-rose-600 font-semibold mt-1 flex items-center gap-1">
                                        <AlertCircle size={11} /> {lineEditError}
                                      </p>
                                    )}
                                  </div>
                                ) : (
                                  <span className="select-all">{s.serial_text}</span>
                                )}
                              </td>
                              <td className="py-2 px-3 text-center">
                                {s.unit_type && (s.unit_type.toLowerCase() === "indoor" || s.unit_type.toLowerCase() === "outdoor") ? (
                                  <span
                                    className={`inline-block px-2 py-0.5 rounded text-[10px] font-bold ${
                                      s.unit_type.toLowerCase() === "indoor"
                                        ? "bg-indigo-50 text-indigo-700 border border-indigo-200"
                                        : "bg-teal-50 text-teal-700 border border-teal-200"
                                    }`}
                                  >
                                    {s.unit_type.toUpperCase()}
                                  </span>
                                ) : (
                                  <span className="text-slate-300">-</span>
                                )}
                              </td>
                              <td className="py-2 px-3 text-center">
                                <span
                                  className={`inline-block px-2 py-0.5 rounded text-[10px] font-bold ${
                                    s.is_flagged
                                      ? "bg-amber-50 text-amber-700 border border-amber-200"
                                      : s.status_label === "Matched"
                                      ? "bg-emerald-50 text-emerald-700 border border-emerald-200"
                                      : "bg-slate-100 text-slate-600 border border-slate-200"
                                  }`}
                                >
                                  {s.status_label}
                                </span>
                              </td>
                              {isAdmin && allowBillModifications && !selectedBill.is_cancelled && (
                                <td className="py-2 px-3 text-right">
                                  {!isEditing && (
                                    <div className="inline-flex items-center gap-1.5 justify-end">
                                      <button
                                        onClick={() => handleStartEditLine(s.line_id, s.serial_text)}
                                        title="Edit Serial Number (Matches in-stock or records)"
                                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-[11px] font-semibold text-indigo-700 bg-indigo-50 hover:bg-indigo-100 border border-indigo-200 transition-colors cursor-pointer"
                                      >
                                        <Pencil size={11} /> Edit
                                      </button>
                                      <button
                                        onClick={() =>
                                          setLineToDelete({
                                             line_id: s.line_id,
                                             serial_text: s.serial_text,
                                             is_matched: s.status_label === "Matched",
                                             model: `${s.brand} ${s.model}`,
                                           })
                                        }
                                        title={
                                          s.status_label === "Matched"
                                            ? "Delete and return to warehouse inward stock"
                                            : "Delete and discard recorded serial history"
                                        }
                                        className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-semibold text-rose-700 bg-rose-50 hover:bg-rose-100 border border-rose-200 transition-colors cursor-pointer"
                                      >
                                        <Trash2 size={11} /> Delete
                                      </button>
                                    </div>
                                  )}
                                </td>
                              )}
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>

              {/* Modal Footer */}
              <div className="shrink-0 bg-slate-50 border-t border-slate-200 px-5 sm:px-6 py-3.5 flex items-center justify-between gap-3 flex-wrap">
                <span className="text-xs text-slate-500">
                  {selectedBill.is_cancelled
                    ? "This bill has been cancelled in TallyPrime / Admin. Serials pending physical return scan by godown staff."
                    : "Ready to print or share delivery challan with dealer."}
                </span>
                <div className="flex items-center gap-2">
                  {isAdmin && allowBillModifications && (
                    <>
                      {!selectedBill.is_cancelled && (
                        <button
                          onClick={() => {
                            setBillToCancel(selectedBill);
                            setCancelReason("");
                            setCancelModalError(null);
                          }}
                          className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-rose-50 border border-rose-200 text-rose-700 text-xs font-bold hover:bg-rose-100 transition-colors shadow-xs cursor-pointer"
                        >
                          <Ban size={14} />
                          Cancel Bill
                        </button>
                      )}
                      <button
                        onClick={() => {
                          setBillToDelete(selectedBill);
                          setDeleteBillError(null);
                        }}
                        className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-rose-600 text-white text-xs font-bold hover:bg-rose-700 transition-colors shadow-xs cursor-pointer"
                      >
                        <Trash2 size={14} />
                        Delete Bill
                      </button>
                    </>
                  )}
                  <button
                    onClick={() => setSelectedBill(null)}
                    className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-200/60 transition-colors cursor-pointer"
                  >
                    Close
                  </button>
                  <button
                    onClick={handleDownloadDetailPdf}
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#3C3489] text-white text-xs font-bold hover:bg-[#2E286B] transition-colors shadow-sm cursor-pointer"
                  >
                    <FileDown size={14} />
                    Download PDF Challan
                  </button>
                </div>
            </div>
          </div>
        </div>
      )}

      {/* 7. Delete Serial Confirmation Modal (Single clean instance) */}
      {lineToDelete && (
        <div className="fixed inset-0 z-60 flex items-center justify-center p-4 bg-slate-900/60 backdrop-blur-xs animate-in fade-in duration-150">
          <div
            className="bg-white w-full max-w-md rounded-2xl shadow-2xl border border-slate-200 overflow-hidden space-y-4 p-6"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start gap-3">
              <div
                className={`p-2.5 rounded-xl border shrink-0 ${
                  lineToDelete.is_matched
                    ? "bg-amber-50 text-amber-700 border-amber-200"
                    : "bg-rose-50 text-rose-700 border-rose-200"
                }`}
              >
                <Trash2 size={22} />
              </div>
              <div>
                <h3 className="text-base font-bold text-slate-900">
                  {lineToDelete.is_matched ? "Delete & Return to Inward Stock?" : "Discard Recorded Serial?"}
                </h3>
                <p className="text-xs text-slate-500 mt-1">
                  Serial <span className="font-mono font-bold text-slate-900">{lineToDelete.serial_text}</span> ({lineToDelete.model})
                </p>
              </div>
            </div>

            <div className="bg-slate-50 rounded-xl p-3.5 border border-slate-200 text-xs text-slate-700 space-y-1.5">
              <p className="font-semibold text-slate-900">Effect of deletion:</p>
              {lineToDelete.is_matched ? (
                <ul className="list-disc pl-4 space-y-1 text-slate-600">
                  <li>
                    <span className="font-medium text-emerald-700">Stock Reversal:</span> This matched serial will be returned to inward warehouse stock and marked as available.
                  </li>
                  <li>
                    <span className="font-medium text-indigo-700">Model Stock Count:</span> Product warehouse stock will be restored by 1 unit.
                  </li>
                  <li>
                    <span className="font-medium text-slate-700">Bill Adjustment:</span> Total units on this bill will decrease by 1.
                  </li>
                </ul>
              ) : (
                <ul className="list-disc pl-4 space-y-1 text-slate-600">
                  <li>
                    <span className="font-medium text-rose-700">Recorded Discard:</span> This serial was recorded only (not in inventory). It will be permanently deleted from this bill.
                  </li>
                  <li>
                    <span className="font-medium text-slate-700">History Cleanup:</span> All dispatch history entries for this recorded serial will be discarded.
                  </li>
                  <li>
                    <span className="font-medium text-slate-700">Bill Adjustment:</span> Total units on this bill will decrease by 1 (warehouse inventory count unaffected).
                  </li>
                </ul>
              )}
            </div>

            {deleteLineError && (
              <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-center gap-2">
                <AlertCircle size={15} className="shrink-0" />
                <span>{deleteLineError}</span>
              </div>
            )}

            <div className="flex items-center justify-end gap-2.5 pt-2 border-t border-slate-100">
              <button
                type="button"
                disabled={isDeletingLine}
                onClick={() => {
                  setLineToDelete(null);
                  setDeleteLineError(null);
                }}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-100 transition-colors cursor-pointer"
              >
                Cancel
              </button>

              <button
                type="button"
                disabled={isDeletingLine}
                onClick={handleExecuteDeleteLine}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-rose-600 hover:bg-rose-700 text-white text-xs font-bold transition-colors shadow-sm disabled:opacity-60 cursor-pointer"
              >
                {isDeletingLine ? (
                  <>
                    <div className="w-3.5 h-3.5 border-2 border-white border-t-transparent rounded-full animate-spin" />
                    <span>Deleting...</span>
                  </>
                ) : (
                  <>
                    <Trash2 size={14} />
                    <span>
                      {lineToDelete.is_matched ? "Yes, Delete & Return to Stock" : "Yes, Discard Serial & History"}
                    </span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 8. Admin Cancel Confirmation Modal */}
      {billToCancel && (
        <div className="fixed inset-0 z-60 flex items-center justify-center p-4 bg-slate-900/60 backdrop-blur-xs animate-in fade-in duration-150">
          <div
            className="bg-white w-full max-w-md rounded-2xl shadow-2xl border border-slate-200 overflow-hidden space-y-4 p-6"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start gap-3">
              <div className="p-2.5 rounded-xl bg-rose-50 text-rose-600 border border-rose-100 shrink-0">
                <AlertTriangle size={24} />
              </div>
              <div>
                <h3 className="text-base font-bold text-slate-900">
                  Cancel Bill #{billToCancel.bill_number}?
                </h3>
                <p className="text-xs text-slate-500 mt-0.5">
                  {billToCancel.shop_name
                    ? `Dispatched to ${billToCancel.shop_name}`
                    : "This outward bill will be marked as cancelled"}
                </p>
              </div>
            </div>

            <div className="bg-slate-50 rounded-xl p-3.5 border border-slate-200 text-xs text-slate-700 space-y-1.5">
              <p className="font-semibold text-slate-900">What happens on cancellation:</p>
              <ul className="list-disc pl-4 space-y-1 text-slate-600">
                <li>
                  <span className="font-medium text-emerald-700">Matched Serials:</span> All verified serial numbers will return to available stock for their specific models immediately.
                </li>
                <li>
                  <span className="font-medium text-amber-700">New / Unmatched Serials:</span> Pre-go-live unrecorded serials will simply be ignored.
                </li>
                <li>
                  <span className="font-medium text-indigo-700">Model Stock Counts:</span> On-hand stock quantities will be restored automatically.
                </li>
              </ul>
            </div>

            <div>
              <label className="block text-xs font-semibold text-slate-700 mb-1">
                Cancellation Reason (Optional)
              </label>
              <input
                type="text"
                value={cancelReason}
                onChange={(e) => setCancelReason(e.target.value)}
                placeholder="e.g. Order cancelled by dealer, bill entered incorrectly..."
                className="w-full px-3 py-2 text-xs rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50"
              />
            </div>

            {cancelModalError && (
              <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-center gap-2">
                <AlertCircle size={15} className="shrink-0" />
                <span>{cancelModalError}</span>
              </div>
            )}

            <div className="flex items-center justify-end gap-2.5 pt-2 border-t border-slate-100">
              <button
                type="button"
                disabled={isCancelling}
                onClick={() => {
                  setBillToCancel(null);
                  setCancelReason("");
                  setCancelModalError(null);
                }}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-100 transition-colors cursor-pointer"
              >
                Keep Bill
              </button>

              <button
                type="button"
                disabled={isCancelling}
                onClick={handleExecuteCancel}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-rose-600 hover:bg-rose-700 text-white text-xs font-bold transition-colors shadow-sm disabled:opacity-60 cursor-pointer"
              >
                {isCancelling ? (
                  <>
                    <div className="w-3.5 h-3.5 border-2 border-white border-t-transparent rounded-full animate-spin" />
                    <span>Cancelling & Returning...</span>
                  </>
                ) : (
                  <>
                    <Ban size={14} />
                    <span>Yes, Cancel & Return Serials</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 9. Permanently Delete Bill Modal */}
      {billToDelete && (
        <div className="fixed inset-0 z-60 flex items-center justify-center p-4 bg-slate-900/60 backdrop-blur-xs animate-in fade-in duration-150">
          <div
            className="bg-white w-full max-w-md rounded-2xl shadow-2xl border border-slate-200 overflow-hidden space-y-4 p-6"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start gap-3">
              <div className="p-2.5 rounded-xl bg-rose-50 text-rose-600 border border-rose-100 shrink-0">
                <Trash2 size={24} />
              </div>
              <div>
                <h3 className="text-base font-bold text-slate-900">
                  Permanently Delete Bill #{billToDelete.bill_number}?
                </h3>
                <p className="text-xs text-slate-500 mt-0.5">
                  {billToDelete.shop_name
                    ? `Dispatched to ${billToDelete.shop_name} (${billToDelete.total_units} unit${billToDelete.total_units > 1 ? "s" : ""})`
                    : "This outward bill dispatch record will be permanently deleted"}
                </p>
              </div>
            </div>

            <div className="bg-slate-50 rounded-xl p-3.5 border border-slate-200 text-xs text-slate-700 space-y-1.5">
              <p className="font-semibold text-slate-900">What happens on permanent deletion:</p>
              <ul className="list-disc pl-4 space-y-1 text-slate-600">
                <li>
                  <span className="font-medium text-rose-700">Dispatch Record Removed:</span> The outward batches, serial scan lines, and dispatch history will be permanently deleted from GA STOCK.
                </li>
                {!billToDelete.is_cancelled && (
                  <li>
                    <span className="font-medium text-emerald-700">Stock Reversal:</span> All verified serial numbers will return to available warehouse stock, and product stock counts will be restored.
                  </li>
                )}
                <li>
                  <span className="font-medium text-slate-700">Tally Invariant:</span> Your Tally accounting data is never altered or written to (read-only).
                </li>
              </ul>
            </div>

            {deleteBillError && (
              <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-center gap-2">
                <AlertCircle size={15} className="shrink-0" />
                <span>{deleteBillError}</span>
              </div>
            )}

            <div className="flex items-center justify-end gap-2.5 pt-2 border-t border-slate-100">
              <button
                type="button"
                disabled={isDeletingBill}
                onClick={() => {
                  setBillToDelete(null);
                  setDeleteBillError(null);
                }}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-100 transition-colors cursor-pointer"
              >
                Keep Bill
              </button>

              <button
                type="button"
                disabled={isDeletingBill}
                onClick={handleExecuteDeleteBill}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-rose-600 hover:bg-rose-700 text-white text-xs font-bold transition-colors shadow-sm disabled:opacity-60 cursor-pointer"
              >
                {isDeletingBill ? (
                  <>
                    <div className="w-3.5 h-3.5 border-2 border-white border-t-transparent rounded-full animate-spin" />
                    <span>Deleting Bill...</span>
                  </>
                ) : (
                  <>
                    <Trash2 size={14} />
                    <span>Yes, Permanently Delete Bill</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 10. Edit / Update Bill Details Modal */}
      {billToEdit && (
        <div className="fixed inset-0 z-60 flex items-center justify-center p-4 bg-slate-900/60 backdrop-blur-xs animate-in fade-in duration-150">
          <div
            className="bg-white w-full max-w-lg rounded-2xl shadow-2xl border border-slate-200 overflow-hidden space-y-4 p-6"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start justify-between pb-2 border-b border-slate-100">
              <div className="flex items-center gap-2.5">
                <div className="p-2 rounded-xl bg-indigo-50 text-indigo-700">
                  <Pencil size={20} />
                </div>
                <div>
                  <h3 className="text-base font-bold text-slate-900">
                    Update Bill #{billToEdit.bill_number} Details
                  </h3>
                  <p className="text-xs text-slate-500">
                    Edit delivery reference, vehicle number, transporter, or remarks
                  </p>
                </div>
              </div>
              <button
                onClick={() => setBillToEdit(null)}
                className="p-1 rounded-lg text-slate-400 hover:text-slate-600 hover:bg-slate-100 cursor-pointer"
              >
                <X size={18} />
              </button>
            </div>

            <div className="space-y-3 text-xs">
              <div>
                <label className="block font-semibold text-slate-700 mb-1">
                  Vehicle / Reg Number
                </label>
                <input
                  type="text"
                  value={billToEdit.vehicle_number}
                  onChange={(e) =>
                    setBillToEdit({ ...billToEdit, vehicle_number: e.target.value.toUpperCase() })
                  }
                  placeholder="e.g. KL-11-AB-1234 or Direct / Local"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50 uppercase font-mono"
                />
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className="block font-semibold text-slate-700 mb-1">
                    Transporter Name
                  </label>
                  <input
                    type="text"
                    value={billToEdit.transporter_name}
                    onChange={(e) =>
                      setBillToEdit({ ...billToEdit, transporter_name: e.target.value })
                    }
                    placeholder="e.g. VRL Logistics, Speed Courier"
                    className="w-full px-3 py-2 rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50"
                  />
                </div>

                <div>
                  <label className="block font-semibold text-slate-700 mb-1">
                    Delivery Note / LR No
                  </label>
                  <input
                    type="text"
                    value={billToEdit.delivery_note}
                    onChange={(e) =>
                      setBillToEdit({ ...billToEdit, delivery_note: e.target.value })
                    }
                    placeholder="e.g. LR-987654"
                    className="w-full px-3 py-2 rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50"
                  />
                </div>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className="block font-semibold text-slate-700 mb-1">
                    Destination City / Place
                  </label>
                  <input
                    type="text"
                    value={billToEdit.destination}
                    onChange={(e) =>
                      setBillToEdit({ ...billToEdit, destination: e.target.value })
                    }
                    placeholder="e.g. Calicut, Kannur, Cochin"
                    className="w-full px-3 py-2 rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50"
                  />
                </div>

                <div>
                  <label className="block font-semibold text-slate-700 mb-1">
                    Dispatch Date
                  </label>
                  <input
                    type="date"
                    value={billToEdit.transaction_date}
                    onChange={(e) =>
                      setBillToEdit({ ...billToEdit, transaction_date: e.target.value })
                    }
                    className="w-full px-3 py-2 rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50"
                  />
                </div>
              </div>

              <div>
                <label className="block font-semibold text-slate-700 mb-1">
                  Remarks / Notes
                </label>
                <textarea
                  rows={2}
                  value={billToEdit.remarks}
                  onChange={(e) =>
                    setBillToEdit({ ...billToEdit, remarks: e.target.value })
                  }
                  placeholder="Optional delivery instructions or notes..."
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 focus:outline-none focus:ring-2 focus:ring-[#3C3489] bg-slate-50/50 resize-none"
                />
              </div>
            </div>

            {updateBillError && (
              <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-center gap-2">
                <AlertCircle size={15} className="shrink-0" />
                <span>{updateBillError}</span>
              </div>
            )}

            <div className="flex items-center justify-end gap-2.5 pt-2 border-t border-slate-100">
              <button
                type="button"
                disabled={isUpdatingBill}
                onClick={() => setBillToEdit(null)}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-100 transition-colors cursor-pointer"
              >
                Cancel
              </button>

              <button
                type="button"
                disabled={isUpdatingBill}
                onClick={handleExecuteUpdateBill}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#3C3489] hover:bg-[#2E286B] text-white text-xs font-bold transition-colors shadow-sm disabled:opacity-60 cursor-pointer"
              >
                {isUpdatingBill ? (
                  <>
                    <div className="w-3.5 h-3.5 border-2 border-white border-t-transparent rounded-full animate-spin" />
                    <span>Saving...</span>
                  </>
                ) : (
                  <>
                    <Check size={14} />
                    <span>Save Bill Details</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
export default BillsPage;
