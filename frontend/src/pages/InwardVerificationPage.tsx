import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  ClipboardCheck,
  Edit3,
  PackageCheck,
  Plus,
  RefreshCw,
  Search,
  Smartphone,
  Trash2,
  User as UserIcon,
  XCircle,
  AlertTriangle,
} from "lucide-react";
import { apiRequest } from "../api/client";
import { useWebSocket } from "../api/useWebSocket";
import { Badge } from "../components/Badge";
import { Modal } from "../components/Modal";
import type { InwardBatchItem, PaginatedProductResponse, Product } from "../types";

interface EditableSerialRow {
  serial_number: string;
  unit_type: string; // "" | "indoor" | "outdoor"
}

export const InwardVerificationPage: React.FC = () => {
  const [batches, setBatches] = useState<InwardBatchItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [searchTerm, setSearchTerm] = useState("");
  const [modelTab, setModelTab] = useState<"all" | "new" | "existing">("all");
  const [error, setError] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);
  const [busyBatchId, setBusyBatchId] = useState<string | null>(null);

  // Edit Modal State
  const [editingBatch, setEditingBatch] = useState<InwardBatchItem | null>(null);
  const [editModeProduct, setEditModeProduct] = useState<"tally" | "rename">("tally");
  const [editModel, setEditModel] = useState("");
  const [editHasDual, setEditHasDual] = useState<boolean>(false);
  const [editInwardType, setEditInwardType] = useState<"stock_in" | "return" | "damaged">("stock_in");
  const [editInvoiceRef, setEditInvoiceRef] = useState("");
  const [editRemarks, setEditRemarks] = useState("");
  const [editSerials, setEditSerials] = useState<EditableSerialRow[]>([]);
  const [newSerialInput, setNewSerialInput] = useState("");

  // Latest Added / Newly Pulled Tally Models State
  const [productQuery, setProductQuery] = useState("");
  const [productResults, setProductResults] = useState<Product[]>([]);
  const [searchingProducts, setSearchingProducts] = useState(false);
  const [selectedTargetProduct, setSelectedTargetProduct] = useState<Product | null>(null);
  const [fetchingTallyLatest, setFetchingTallyLatest] = useState(false);
  const [tallyFetchedOnly, setTallyFetchedOnly] = useState(false);
  const [tallyFetchStatus, setTallyFetchStatus] = useState<string | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);
  const [savingEdit, setSavingEdit] = useState(false);

  // Reject Modal State
  const [rejectingBatch, setRejectingBatch] = useState<InwardBatchItem | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [rejecting, setRejecting] = useState(false);

  // Verify Confirmation Modal State
  const [confirmVerifyBatch, setConfirmVerifyBatch] = useState<InwardBatchItem | null>(null);

  const fetchPending = useCallback(async (showSpinner = true) => {
    try {
      if (showSpinner) setLoading(true);
      const data = await apiRequest<InwardBatchItem[]>("/inward/pending", {
        cache: false,
        forceRefresh: true,
      });
      setBatches(data);
      setError(null);
    } catch (err: any) {
      setError(err.message || "Failed to load pending inward verifications.");
    } finally {
      if (showSpinner) setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchPending(true);
  }, [fetchPending]);

  useWebSocket((event) => {
    if (
      event === "inward_pending" ||
      event === "inward_verified" ||
      event === "stock_updated" ||
      event === "product_updated"
    ) {
      fetchPending(false);
    }
  });

  // Fetch latest added Tally models when modal is open in "tally" mode (unless locked to newly fetched items)
  useEffect(() => {
    if (!editingBatch || editModeProduct !== "tally" || tallyFetchedOnly) return;
    const q = productQuery.trim();
    const timer = setTimeout(async () => {
      try {
        setSearchingProducts(true);
        const res = await apiRequest<PaginatedProductResponse>(
          `/products/paginated?limit=25&offset=0&active_only=true&sort=newest&source=TALLY${q ? `&q=${encodeURIComponent(q)}` : ""}`,
          { cache: false, forceRefresh: true }
        );
        setProductResults(res.items || []);
      } catch {
        setProductResults([]);
      } finally {
        setSearchingProducts(false);
      }
    }, 180);
    return () => clearTimeout(timer);
  }, [editingBatch, editModeProduct, productQuery, tallyFetchedOnly]);

  const handleFetchLatestTallyStock = async () => {
    setFetchingTallyLatest(true);
    setTallyFetchStatus(null);
    setModalError(null);
    try {
      const res = await apiRequest<{
        status: string;
        tally_reachable: boolean;
        new_count: number;
        created_products: Product[];
        message: string;
      }>("/tally/sync-latest-stock-items", { method: "POST" });

      if (res.new_count > 0 && Array.isArray(res.created_products) && res.created_products.length > 0) {
        setProductResults(res.created_products);
        setTallyFetchedOnly(true);
        setProductQuery("");
        setTallyFetchStatus(
          `Fetched ${res.new_count} newly added model${res.new_count > 1 ? "s" : ""} from Tally. Select one below to auto-fill Brand & Category.`
        );
      } else {
        setTallyFetchedOnly(false);
        setTallyFetchStatus(res.message || "No new models found in Tally yet. Showing latest Tally models.");
      }
    } catch (err: any) {
      setModalError(err.message || "Failed to fetch latest Tally stock items.");
    } finally {
      setFetchingTallyLatest(false);
    }
  };

  const openEditModal = (batch: InwardBatchItem) => {
    setEditingBatch(batch);
    setEditModeProduct("tally");
    setEditModel(batch.model || "");
    setEditHasDual(Boolean(batch.has_dual_serial));
    setEditInwardType((batch.inward_type as "stock_in" | "return" | "damaged") || "stock_in");
    setEditInvoiceRef(batch.invoice_reference || "");
    setEditRemarks(batch.remarks || "");
    setEditSerials(
      (batch.serials || []).map((sn) => ({
        serial_number: sn,
        unit_type: batch.unit_types?.[sn] || "",
      }))
    );
    setNewSerialInput("");
    setProductQuery("");
    setSelectedTargetProduct(null);
    setTallyFetchedOnly(false);
    setTallyFetchStatus(null);
    setModalError(null);
  };

  const handleSaveEdit = async (andVerify: boolean) => {
    if (!editingBatch) return;
    const cleanedRows = editSerials
      .map((r) => ({
        serial_number: r.serial_number.trim().toUpperCase(),
        unit_type: r.unit_type ? r.unit_type : null,
      }))
      .filter((r) => r.serial_number.length > 0);

    if (cleanedRows.length === 0) {
      setModalError("At least one serial number is required.");
      return;
    }

    if (editModeProduct === "tally" && !selectedTargetProduct) {
      setModalError("Select a Tally model from the list below (or click Latest Tally Stock to fetch new ones).");
      return;
    }

    setSavingEdit(true);
    setModalError(null);

    try {
      const payload: Record<string, any> = {
        inward_type: editInwardType,
        invoice_reference: editInvoiceRef.trim() || null,
        remarks: editRemarks.trim() || null,
        has_dual_serial: editHasDual,
        serials: cleanedRows,
      };

      if (editModeProduct === "tally" && selectedTargetProduct) {
        payload.product_id = selectedTargetProduct.id;
      } else {
        payload.model = editModel.trim().toUpperCase();
      }

      await apiRequest<InwardBatchItem>(`/inward/batches/${editingBatch.id}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });

      if (andVerify) {
        const verified = await apiRequest<InwardBatchItem>(`/inward/batches/${editingBatch.id}/verify`, {
          method: "POST",
        });
        setSuccessMsg(
          `Verified ${verified.brand} ${verified.model} (${verified.quantity} serials) and added to stock.`
        );
      } else {
        setSuccessMsg("Pending inward changes saved.");
      }

      setEditingBatch(null);
      await fetchPending(false);
    } catch (err: any) {
      setModalError(err.message || "Failed to update pending inward.");
    } finally {
      setSavingEdit(false);
    }
  };

  const handleConfirmVerify = async () => {
    if (!confirmVerifyBatch) return;
    const batch = confirmVerifyBatch;
    setBusyBatchId(batch.id);
    setError(null);
    setSuccessMsg(null);
    try {
      const verified = await apiRequest<InwardBatchItem>(`/inward/batches/${batch.id}/verify`, {
        method: "POST",
      });
      setConfirmVerifyBatch(null);
      setSuccessMsg(
        `Verified ${verified.brand} ${verified.model} (${verified.quantity} serials) and updated inventory stock.`
      );
      await fetchPending(false);
    } catch (err: any) {
      setError(err.message || "Verification failed.");
      setConfirmVerifyBatch(null);
    } finally {
      setBusyBatchId(null);
    }
  };

  const handleConfirmReject = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!rejectingBatch) return;
    setRejecting(true);
    setError(null);
    try {
      await apiRequest<InwardBatchItem>(`/inward/batches/${rejectingBatch.id}/reject`, {
        method: "POST",
        body: JSON.stringify({ reason: rejectReason.trim() || null }),
      });
      setSuccessMsg(
        `Rejected pending inward for ${rejectingBatch.brand} ${rejectingBatch.model}. Stock was not modified.`
      );
      setRejectingBatch(null);
      setRejectReason("");
      await fetchPending(false);
    } catch (err: any) {
      setError(err.message || "Failed to reject batch.");
    } finally {
      setRejecting(false);
    }
  };

  const searchMatchedBatches = useMemo(() => {
    const q = searchTerm.trim().toLowerCase();
    if (!q) return batches;
    return batches.filter((b) => {
      if (b.brand?.toLowerCase().includes(q)) return true;
      if (b.model?.toLowerCase().includes(q)) return true;
      if (b.product_name?.toLowerCase().includes(q)) return true;
      if (b.received_by_name?.toLowerCase().includes(q)) return true;
      if (b.device_label?.toLowerCase().includes(q)) return true;
      if (b.invoice_reference?.toLowerCase().includes(q)) return true;
      return (b.serials || []).some((s) => s.toLowerCase().includes(q));
    });
  }, [batches, searchTerm]);

  const newModelCount = useMemo(
    () => searchMatchedBatches.filter((b) => b.product_source === "MANUAL").length,
    [searchMatchedBatches]
  );

  const existingModelCount = searchMatchedBatches.length - newModelCount;

  const filteredBatches = useMemo(() => {
    if (modelTab === "new") {
      return searchMatchedBatches.filter((b) => b.product_source === "MANUAL");
    }
    if (modelTab === "existing") {
      return searchMatchedBatches.filter((b) => b.product_source !== "MANUAL");
    }
    return searchMatchedBatches;
  }, [searchMatchedBatches, modelTab]);

  const inwardTypeBadge = (tp: string) => {
    if (tp === "return") return <Badge variant="blue" label="Return" size="sm" />;
    if (tp === "damaged") return <Badge variant="red" label="Damaged" size="sm" />;
    return <Badge variant="green" label="Stock In" size="sm" />;
  };

  const isBatchUnresolved = (b: InwardBatchItem) =>
    b.product_source === "MANUAL" || (b.brand || "").trim().toUpperCase() === "PENDING";

  const addSerialRow = () => {
    const clean = newSerialInput.trim().toUpperCase();
    if (!clean) return;
    if (editSerials.some((r) => r.serial_number.toUpperCase() === clean)) {
      setModalError(`Serial '${clean}' is already in this batch.`);
      return;
    }
    setModalError(null);
    setEditSerials((prev) => [
      ...prev,
      {
        serial_number: clean,
        unit_type: editHasDual
          ? prev.filter((x) => x.unit_type === "indoor").length <=
            prev.filter((x) => x.unit_type === "outdoor").length
            ? "indoor"
            : "outdoor"
          : "",
      },
    ]);
    setNewSerialInput("");
  };

  return (
    <div className="space-y-6 animate-fade-in pb-12">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-2.5">
            <h1 className="text-2xl font-bold text-slate-900 tracking-tight">
              Mobile Inward Verification
            </h1>
            <span className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-bold bg-amber-100 text-amber-800 border border-amber-200">
              {batches.length} pending
            </span>
          </div>
          <p className="text-xs text-slate-500 mt-1">
            Review mobile inward scans and newly added models before they enter godown stock.
          </p>
        </div>

        <div className="flex items-center gap-2.5">
          <div className="relative">
            <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
            <input
              type="text"
              value={searchTerm}
              onChange={(e) => setSearchTerm(e.target.value)}
              placeholder="Search serial, model, staff..."
              className="pl-9 pr-3 py-2 text-xs bg-white border border-slate-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-indigo-500/20 focus:border-indigo-500 w-56 sm:w-64"
            />
          </div>
          <button
            onClick={() => fetchPending(true)}
            className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-semibold text-slate-700 bg-white border border-slate-200 rounded-xl hover:bg-slate-50 transition-colors cursor-pointer"
          >
            <RefreshCw size={14} className={loading ? "animate-spin" : ""} />
            Refresh
          </button>
        </div>
      </div>

      {/* Feedback Banners */}
      {error && (
        <div className="p-3.5 rounded-xl bg-rose-50 border border-rose-200 text-rose-700 text-xs font-medium flex items-center justify-between gap-2">
          <span>{error}</span>
          <button onClick={() => setError(null)} className="text-rose-500 hover:text-rose-700 font-bold cursor-pointer">
            ✕
          </button>
        </div>
      )}
      {successMsg && (
        <div className="p-3.5 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs font-medium flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <CheckCircle2 size={16} className="text-emerald-600 shrink-0" />
            <span>{successMsg}</span>
          </div>
          <button onClick={() => setSuccessMsg(null)} className="text-emerald-600 hover:text-emerald-800 font-bold cursor-pointer">
            ✕
          </button>
        </div>
      )}

      {/* Separate Tabs for New (Manual) Models vs Catalog Models */}
      {batches.length > 0 && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => setModelTab("all")}
              className={`px-3.5 py-2 rounded-xl text-xs font-bold border transition-colors cursor-pointer ${
                modelTab === "all"
                  ? "bg-slate-900 text-white border-slate-900"
                  : "bg-white text-slate-600 border-slate-200 hover:bg-slate-50"
              }`}
            >
              All Pending ({searchMatchedBatches.length})
            </button>
            <button
              type="button"
              onClick={() => setModelTab("new")}
              className={`inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-bold border transition-colors cursor-pointer ${
                modelTab === "new"
                  ? "bg-amber-600 text-white border-amber-600"
                  : newModelCount > 0
                  ? "bg-amber-50 text-amber-900 border-amber-300 hover:bg-amber-100"
                  : "bg-white text-slate-500 border-slate-200 hover:bg-slate-50"
              }`}
            >
              <AlertTriangle size={13} />
              New Models (Not in Tally) ({newModelCount})
            </button>
            <button
              type="button"
              onClick={() => setModelTab("existing")}
              className={`px-3.5 py-2 rounded-xl text-xs font-bold border transition-colors cursor-pointer ${
                modelTab === "existing"
                  ? "bg-indigo-600 text-white border-indigo-600"
                  : "bg-white text-slate-600 border-slate-200 hover:bg-slate-50"
              }`}
            >
              Existing Catalog Models ({existingModelCount})
            </button>
          </div>

          {newModelCount > 0 && modelTab !== "new" && (
            <div className="p-3 rounded-xl bg-amber-50 border border-amber-200 text-amber-900 text-xs flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <AlertTriangle size={15} className="text-amber-600 shrink-0" />
                <span>
                  <strong>{newModelCount}</strong> inward batch{newModelCount > 1 ? "es use" : " uses"} a{" "}
                  <strong>New Model</strong> added manually on mobile (not in Tally yet).
                </span>
              </div>
              <button
                type="button"
                onClick={() => setModelTab("new")}
                className="px-3 py-1 rounded-lg bg-amber-600 hover:bg-amber-700 text-white font-bold text-[11px] cursor-pointer"
              >
                View New Models Only
              </button>
            </div>
          )}
        </div>
      )}

      {/* List */}
      {loading && batches.length === 0 ? (
        <div className="bg-white border border-slate-200 rounded-2xl p-12 text-center text-slate-500 text-sm">
          Loading pending mobile inward submissions...
        </div>
      ) : filteredBatches.length === 0 ? (
        <div className="bg-white border border-slate-200 rounded-2xl p-12 text-center">
          <div className="w-12 h-12 rounded-2xl bg-emerald-50 text-emerald-600 flex items-center justify-center mx-auto mb-3">
            <PackageCheck size={24} />
          </div>
          <h3 className="text-sm font-bold text-slate-900">
            {modelTab === "new" ? "No Pending New-Model Inwards" : "No Pending Mobile Inwards"}
          </h3>
          <p className="text-xs text-slate-500 mt-1">
            {searchTerm
              ? "No pending batches match your search filter."
              : modelTab === "new"
              ? "None of the pending batches use newly created manual models."
              : "All mobile inward submissions have been verified or rejected."}
          </p>
        </div>
      ) : (
        <div className="space-y-4">
          {filteredBatches.map((batch) => {
            const isManualModel = batch.product_source === "MANUAL";
            const isDual = Boolean(batch.has_dual_serial);
            const effectiveUnits = isDual ? Math.floor(batch.quantity / 2) : batch.quantity;
            const isBusy = busyBatchId === batch.id;

            return (
              <div
                key={batch.id}
                className={`bg-white border rounded-2xl p-5 shadow-xs transition-all ${
                  isManualModel
                    ? "border-amber-300 ring-1 ring-amber-200/70 hover:border-amber-400"
                    : "border-slate-200 hover:border-slate-300"
                }`}
              >
                <div className="flex flex-col lg:flex-row lg:items-start justify-between gap-4">
                  {/* Left Summary */}
                  <div className="space-y-2 flex-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      {inwardTypeBadge(batch.inward_type)}
                      {batch.category_name && (
                        <span className="px-2 py-0.5 rounded-md text-[11px] font-semibold bg-slate-100 text-slate-700 border border-slate-200">
                          {batch.category_name}
                        </span>
                      )}
                      {isDual ? (
                        <span className="px-2 py-0.5 rounded-md text-[11px] font-bold bg-indigo-50 text-indigo-700 border border-indigo-200">
                          Dual Serial (Indoor + Outdoor)
                        </span>
                      ) : (
                        <span className="px-2 py-0.5 rounded-md text-[11px] font-medium bg-slate-50 text-slate-600 border border-slate-200">
                          Single Serial
                        </span>
                      )}
                      {isManualModel && (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-bold bg-amber-50 text-amber-800 border border-amber-300">
                          <AlertTriangle size={12} />
                          New Manual Model (Not in Tally yet)
                        </span>
                      )}
                    </div>

                    <div>
                      <h3 className="text-base font-bold text-slate-900">
                        {batch.brand} {batch.model}
                      </h3>
                      <p className="text-xs text-slate-500">
                        {batch.product_name}
                      </p>
                    </div>

                    <div className="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-xs text-slate-600 pt-1">
                      <span className="inline-flex items-center gap-1.5 font-medium text-slate-800">
                        <ClipboardCheck size={14} className="text-indigo-600" />
                        {isDual
                          ? `${batch.quantity} serials (${effectiveUnits} complete unit${effectiveUnits === 1 ? "" : "s"})`
                          : `${batch.quantity} unit${batch.quantity === 1 ? "" : "s"}`}
                      </span>
                      <span className="inline-flex items-center gap-1.5">
                        <UserIcon size={13} className="text-slate-400" />
                        {batch.received_by_name}
                      </span>
                      {batch.device_label && (
                        <span className="inline-flex items-center gap-1.5">
                          <Smartphone size={13} className="text-slate-400" />
                          {batch.device_label}
                        </span>
                      )}
                      <span className="text-slate-400">
                        Date: {batch.transaction_date} • Scanned{" "}
                        {new Date(batch.created_at).toLocaleString()}
                      </span>
                    </div>

                    {(batch.invoice_reference || batch.remarks) && (
                      <div className="text-xs text-slate-600 bg-slate-50 rounded-xl px-3 py-2 border border-slate-100">
                        {batch.invoice_reference && (
                          <span className="mr-4">
                            <strong>Ref:</strong> {batch.invoice_reference}
                          </span>
                        )}
                        {batch.remarks && (
                          <span>
                            <strong>Remarks:</strong> {batch.remarks}
                          </span>
                        )}
                      </div>
                    )}

                    {/* Scanned Serials */}
                    <div className="pt-2">
                      <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400 mb-1.5">
                        Scanned Serial Numbers ({batch.serials.length})
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {batch.serials.map((sn) => {
                          const ut = batch.unit_types?.[sn];
                          return (
                            <span
                              key={sn}
                              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-50 border border-slate-200 font-mono text-xs text-slate-800"
                            >
                              <span>{sn}</span>
                              {ut && (
                                <span
                                  className={`text-[10px] font-sans font-bold uppercase px-1.5 py-0.2 rounded ${
                                    ut === "indoor"
                                      ? "bg-indigo-100 text-indigo-700"
                                      : "bg-teal-100 text-teal-700"
                                  }`}
                                >
                                  {ut}
                                </span>
                              )}
                            </span>
                          );
                        })}
                      </div>
                    </div>
                  </div>

                  {/* Right Action Buttons */}
                  <div className="flex flex-row lg:flex-col items-stretch sm:items-center lg:items-stretch gap-2 shrink-0 lg:w-48">
                    {isBatchUnresolved(batch) ? (
                      <>
                        <button
                          disabled={isBusy}
                          onClick={() => openEditModal(batch)}
                          className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2.5 rounded-xl bg-amber-600 hover:bg-amber-700 disabled:opacity-50 text-white text-xs font-bold shadow-xs transition-colors cursor-pointer"
                        >
                          <Edit3 size={14} />
                          Resolve & Map Model
                        </button>
                        <button
                          disabled
                          title="Resolve this new model from Tally first before verifying stock"
                          className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2 rounded-xl bg-slate-100 text-slate-400 border border-slate-200 text-xs font-bold cursor-not-allowed"
                        >
                          <CheckCircle2 size={15} />
                          Verify & Add Stock
                        </button>
                        <span className="text-[10px] text-amber-700 font-semibold text-center leading-tight">
                          Resolve from Tally before verifying stock
                        </span>
                      </>
                    ) : (
                      <>
                        <button
                          disabled={isBusy}
                          onClick={() => setConfirmVerifyBatch(batch)}
                          className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2.5 rounded-xl bg-emerald-600 hover:bg-emerald-700 disabled:opacity-50 text-white text-xs font-bold shadow-xs transition-colors cursor-pointer"
                        >
                          <CheckCircle2 size={15} />
                          {isBusy ? "Verifying..." : "Verify & Add Stock"}
                        </button>
                        <button
                          disabled={isBusy}
                          onClick={() => openEditModal(batch)}
                          className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2 rounded-xl bg-indigo-50 hover:bg-indigo-100 text-indigo-700 border border-indigo-200 text-xs font-bold transition-colors cursor-pointer"
                        >
                          <Edit3 size={14} />
                          Edit / Map Model
                        </button>
                      </>
                    )}
                    <button
                      disabled={isBusy}
                      onClick={() => {
                        setRejectingBatch(batch);
                        setRejectReason("");
                      }}
                      className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2 rounded-xl bg-white hover:bg-rose-50 text-rose-600 border border-rose-200 text-xs font-semibold transition-colors cursor-pointer"
                    >
                      <XCircle size={14} />
                      Reject
                    </button>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Edit & Verify Modal */}
      <Modal
        isOpen={Boolean(editingBatch)}
        onClose={() => !savingEdit && setEditingBatch(null)}
        title="Review & Edit Pending Inward"
        subtitle="Adjust model details, switch Dual/Single mode, map to a Tally model, or edit serials before adding stock."
        maxWidth="2xl"
      >
        {editingBatch && (
          <div className="space-y-5">
            {modalError && (
              <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 text-rose-700 text-xs font-medium">
                {modalError}
              </div>
            )}

            {/* Model Mode Switch */}
            <div className="space-y-3">
              <div className="flex items-center gap-2 bg-slate-100 p-1 rounded-xl">
                <button
                  type="button"
                  onClick={() => setEditModeProduct("tally")}
                  className={`flex-1 py-2 px-3 rounded-lg text-xs font-bold transition-colors cursor-pointer ${
                    editModeProduct === "tally"
                      ? "bg-white text-indigo-700 shadow-xs"
                      : "text-slate-600 hover:text-slate-900"
                  }`}
                >
                  Select Latest / Tally Model (Auto Brand & Category)
                </button>
                <button
                  type="button"
                  onClick={() => setEditModeProduct("rename")}
                  className={`py-2 px-3 rounded-lg text-xs font-bold transition-colors cursor-pointer ${
                    editModeProduct === "rename"
                      ? "bg-white text-slate-900 shadow-xs"
                      : "text-slate-600 hover:text-slate-900"
                  }`}
                >
                  Edit Model Text Only
                </button>
              </div>

              {editModeProduct === "tally" ? (
                <div className="space-y-2.5 p-3.5 rounded-xl bg-indigo-50/40 border border-indigo-200">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <div className="text-[11px] font-bold text-indigo-950">
                        {tallyFetchedOnly
                          ? `Newly Fetched Tally Models (${productResults.length})`
                          : "Latest Added Tally Models"}
                      </div>
                      <div className="text-[10.5px] text-slate-500">
                        Select a model to automatically link its Brand, Category & Serial Mode.
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {tallyFetchedOnly && (
                        <button
                          type="button"
                          onClick={() => {
                            setTallyFetchedOnly(false);
                            setTallyFetchStatus(null);
                          }}
                          className="px-2.5 py-1.5 rounded-lg bg-white border border-slate-200 text-slate-600 hover:bg-slate-50 text-[11px] font-semibold cursor-pointer"
                        >
                          Show All Latest
                        </button>
                      )}
                      <button
                        type="button"
                        disabled={fetchingTallyLatest}
                        onClick={handleFetchLatestTallyStock}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-700 disabled:opacity-50 text-white text-[11px] font-bold shadow-xs transition-colors cursor-pointer"
                      >
                        <RefreshCw size={12} className={fetchingTallyLatest ? "animate-spin" : ""} />
                        {fetchingTallyLatest ? "Fetching Tally..." : "Latest Tally Stock"}
                      </button>
                    </div>
                  </div>

                  {tallyFetchStatus && (
                    <div className="px-3 py-2 rounded-lg bg-white border border-indigo-200 text-[11px] text-indigo-900 font-medium">
                      {tallyFetchStatus}
                    </div>
                  )}

                  {!tallyFetchedOnly && (
                    <div className="relative">
                      <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
                      <input
                        type="text"
                        value={productQuery}
                        onChange={(e) => setProductQuery(e.target.value)}
                        placeholder="Filter latest Tally models..."
                        className="w-full pl-8 pr-3 py-2 text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500"
                      />
                    </div>
                  )}

                  {selectedTargetProduct && (
                    <div className="p-2.5 rounded-lg bg-emerald-50 border border-emerald-200 text-xs text-emerald-900 flex items-center justify-between gap-2">
                      <div className="space-y-0.5 min-w-0">
                        <div className="font-bold break-words">{selectedTargetProduct.model}</div>
                        <div className="text-[11px] text-emerald-800">
                          <strong>Brand:</strong> {selectedTargetProduct.brand} •{" "}
                          <strong>Category:</strong> {selectedTargetProduct.category_name} •{" "}
                          {selectedTargetProduct.has_dual_serial ? "Dual (IDU+ODU)" : "Single Unit"}
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => setSelectedTargetProduct(null)}
                        className="text-emerald-700 font-bold hover:underline shrink-0 cursor-pointer"
                      >
                        Change
                      </button>
                    </div>
                  )}

                  <div className="max-h-48 overflow-y-auto divide-y divide-slate-100 bg-white rounded-lg border border-slate-200">
                    {searchingProducts || fetchingTallyLatest ? (
                      <div className="p-3 text-xs text-slate-500 text-center">
                        {fetchingTallyLatest ? "Checking TallyPrime for newly added models..." : "Loading latest Tally models..."}
                      </div>
                    ) : productResults.length === 0 ? (
                      <div className="p-3 text-xs text-slate-500 text-center">
                        No matching Tally models found. Click "Latest Tally Stock" after adding in Tally.
                      </div>
                    ) : (
                      productResults.map((p) => {
                        const isChosen = selectedTargetProduct?.id === p.id;
                        return (
                          <button
                            key={p.id}
                            type="button"
                            onClick={() => {
                              setSelectedTargetProduct(p);
                              if (typeof p.has_dual_serial === "boolean") {
                                setEditHasDual(p.has_dual_serial);
                              }
                            }}
                            className={`w-full text-left px-3 py-2.5 text-xs hover:bg-indigo-50/70 transition-colors cursor-pointer ${
                              isChosen ? "bg-indigo-50 text-indigo-950" : "text-slate-700"
                            }`}
                          >
                            <div className={`whitespace-normal break-words ${isChosen ? "font-bold" : "font-semibold"}`}>
                              {p.model}
                            </div>
                            <div className="text-[11px] text-slate-500 mt-0.5 flex flex-wrap items-center gap-x-2">
                              <span>Brand: <strong>{p.brand}</strong></span>
                              <span>•</span>
                              <span>Category: <strong>{p.category_name}</strong></span>
                              <span>•</span>
                              <span>{p.has_dual_serial ? "Dual" : "Single"}</span>
                            </div>
                          </button>
                        );
                      })
                    )}
                  </div>
                </div>
              ) : (
                <div className="space-y-2 p-3.5 rounded-xl bg-slate-50 border border-slate-200">
                  <label className="block text-[11px] font-bold text-slate-600">
                    Current Model Number (Manual)
                  </label>
                  <input
                    type="text"
                    value={editModel}
                    onChange={(e) => setEditModel(e.target.value.toUpperCase())}
                    placeholder="Enter model number..."
                    className="w-full px-3 py-2 text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500 uppercase"
                  />
                </div>
              )}
            </div>

            {/* Dual Serial & Batch Metadata */}
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label className="block text-[11px] font-bold text-slate-600 mb-1">Serial Mode</label>
                <div className="flex rounded-lg border border-slate-200 overflow-hidden">
                  <button
                    type="button"
                    onClick={() => setEditHasDual(false)}
                    className={`flex-1 py-2 text-xs font-bold cursor-pointer ${
                      !editHasDual ? "bg-slate-900 text-white" : "bg-white text-slate-600"
                    }`}
                  >
                    Single Unit
                  </button>
                  <button
                    type="button"
                    onClick={() => setEditHasDual(true)}
                    className={`flex-1 py-2 text-xs font-bold cursor-pointer ${
                      editHasDual ? "bg-indigo-600 text-white" : "bg-white text-slate-600"
                    }`}
                  >
                    Dual (IDU+ODU)
                  </button>
                </div>
              </div>

              <div>
                <label className="block text-[11px] font-bold text-slate-600 mb-1">Inward Type</label>
                <select
                  value={editInwardType}
                  onChange={(e) => setEditInwardType(e.target.value as any)}
                  className="w-full px-3 py-2 text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500"
                >
                  <option value="stock_in">Stock In (Company)</option>
                  <option value="return">Returned Product</option>
                  <option value="damaged">Damaged Unit</option>
                </select>
              </div>

              <div>
                <label className="block text-[11px] font-bold text-slate-600 mb-1">Invoice Reference</label>
                <input
                  type="text"
                  value={editInvoiceRef}
                  onChange={(e) => setEditInvoiceRef(e.target.value)}
                  placeholder="Optional ref..."
                  className="w-full px-3 py-2 text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500"
                />
              </div>
            </div>

            <div>
              <label className="block text-[11px] font-bold text-slate-600 mb-1">Remarks</label>
              <input
                type="text"
                value={editRemarks}
                onChange={(e) => setEditRemarks(e.target.value)}
                placeholder="Optional remarks..."
                className="w-full px-3 py-2 text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500"
              />
            </div>

            {/* Serials Editor */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <label className="text-[11px] font-bold uppercase tracking-wider text-slate-500">
                  Scanned Serials ({editSerials.length})
                </label>
                {editHasDual && (
                  <span className="text-[11px] font-semibold text-indigo-700">
                    Indoor: {editSerials.filter((r) => r.unit_type === "indoor").length} • Outdoor:{" "}
                    {editSerials.filter((r) => r.unit_type === "outdoor").length}
                  </span>
                )}
              </div>

              <div className="space-y-2 max-h-56 overflow-y-auto pr-1">
                {editSerials.map((row, idx) => (
                  <div key={idx} className="flex items-center gap-2">
                    <span className="text-[11px] font-bold text-slate-400 w-5">{idx + 1}.</span>
                    <input
                      type="text"
                      value={row.serial_number}
                      onChange={(e) => {
                        const val = e.target.value.toUpperCase();
                        setEditSerials((prev) =>
                          prev.map((item, i) => (i === idx ? { ...item, serial_number: val } : item))
                        );
                      }}
                      className="flex-1 px-3 py-1.5 font-mono text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500"
                    />
                    {editHasDual && (
                      <select
                        value={row.unit_type}
                        onChange={(e) => {
                          const val = e.target.value;
                          setEditSerials((prev) =>
                            prev.map((item, i) => (i === idx ? { ...item, unit_type: val } : item))
                          );
                        }}
                        className="px-2.5 py-1.5 text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500"
                      >
                        <option value="">Select Unit...</option>
                        <option value="indoor">INDOOR</option>
                        <option value="outdoor">OUTDOOR</option>
                      </select>
                    )}
                    <button
                      type="button"
                      onClick={() => setEditSerials((prev) => prev.filter((_, i) => i !== idx))}
                      className="p-1.5 rounded-lg text-slate-400 hover:text-rose-600 hover:bg-rose-50 cursor-pointer"
                      title="Remove serial"
                    >
                      <Trash2 size={14} />
                    </button>
                  </div>
                ))}
              </div>

              <div className="flex items-center gap-2 pt-1">
                <input
                  type="text"
                  value={newSerialInput}
                  onChange={(e) => setNewSerialInput(e.target.value.toUpperCase())}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      addSerialRow();
                    }
                  }}
                  placeholder="Add serial number..."
                  className="flex-1 px-3 py-1.5 font-mono text-xs bg-slate-50 border border-slate-200 rounded-lg focus:outline-none focus:border-indigo-500"
                />
                <button
                  type="button"
                  onClick={addSerialRow}
                  className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-900 text-white text-xs font-semibold cursor-pointer"
                >
                  <Plus size={13} />
                  Add
                </button>
              </div>
            </div>

            {/* Footer */}
            {isBatchUnresolved(editingBatch) && !(editModeProduct === "tally" && selectedTargetProduct) && (
              <div className="p-2.5 rounded-xl bg-amber-50 border border-amber-200 text-amber-900 text-[11px] font-medium flex items-center gap-2">
                <AlertTriangle size={14} className="text-amber-600 shrink-0" />
                <span>
                  This is an unresolved <strong>New Model</strong>. Select a Tally model above (or click{" "}
                  <strong>Latest Tally Stock</strong>) before verifying and adding stock.
                </span>
              </div>
            )}
            <div className="flex flex-wrap items-center justify-end gap-2 pt-3 border-t border-slate-100">
              <button
                type="button"
                disabled={savingEdit}
                onClick={() => setEditingBatch(null)}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-100 cursor-pointer"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={savingEdit}
                onClick={() => handleSaveEdit(false)}
                className="px-4 py-2 rounded-xl text-xs font-bold text-indigo-700 bg-indigo-50 hover:bg-indigo-100 border border-indigo-200 cursor-pointer"
              >
                {savingEdit ? "Saving..." : "Save Changes"}
              </button>
              <button
                type="button"
                disabled={
                  savingEdit ||
                  (isBatchUnresolved(editingBatch) && !(editModeProduct === "tally" && selectedTargetProduct))
                }
                onClick={() => handleSaveEdit(true)}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-bold text-white bg-emerald-600 hover:bg-emerald-700 disabled:bg-slate-200 disabled:text-slate-400 disabled:cursor-not-allowed cursor-pointer"
              >
                <CheckCircle2 size={14} />
                {savingEdit ? "Processing..." : "Save & Verify Stock"}
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Verify Confirmation Modal */}
      <Modal
        isOpen={Boolean(confirmVerifyBatch)}
        onClose={() => !busyBatchId && setConfirmVerifyBatch(null)}
        title="Verify & Add to Godown Stock?"
        subtitle="Please confirm the model, serials, and stock quantity before updating inventory."
        maxWidth="md"
      >
        {confirmVerifyBatch && (() => {
          const isDual = Boolean(confirmVerifyBatch.has_dual_serial);
          const unitCount = isDual
            ? Math.floor(confirmVerifyBatch.quantity / 2)
            : confirmVerifyBatch.quantity;
          const isManual = confirmVerifyBatch.product_source === "MANUAL";
          const isBusy = busyBatchId === confirmVerifyBatch.id;

          return (
            <div className="space-y-4">
              {isManual && (
                <div className="p-3 rounded-xl bg-amber-50 border border-amber-200 text-amber-900 text-xs flex items-start gap-2">
                  <AlertTriangle size={15} className="text-amber-600 shrink-0 mt-0.5" />
                  <span>
                    This is a <strong>New Manual Model</strong> not in Tally yet. Confirm it is correct, or use{" "}
                    <strong>Edit / Map Model</strong> if it matches an existing catalog model.
                  </span>
                </div>
              )}

              <div className="p-3.5 rounded-xl bg-slate-50 border border-slate-200 space-y-2 text-xs">
                <div>
                  <span className="text-slate-500">Model:</span>{" "}
                  <strong className="text-slate-900 break-words">{confirmVerifyBatch.model}</strong>
                </div>
                <div className="flex flex-wrap gap-x-4 gap-y-1 text-slate-600">
                  <span>
                    <strong>Stock Impact:</strong>{" "}
                    {confirmVerifyBatch.inward_type === "damaged"
                      ? `0 saleable stock (${confirmVerifyBatch.quantity} damaged serials)`
                      : `+${unitCount} unit${unitCount === 1 ? "" : "s"} (${confirmVerifyBatch.quantity} serials)`}
                  </span>
                  <span>
                    <strong>Mode:</strong> {isDual ? "Dual (IDU+ODU)" : "Single"}
                  </span>
                </div>
                <div className="text-slate-500">
                  Scanned by <strong className="text-slate-700">{confirmVerifyBatch.received_by_name}</strong>
                  {confirmVerifyBatch.device_label ? ` (${confirmVerifyBatch.device_label})` : ""}
                </div>
                <div className="pt-1 flex flex-wrap gap-1 max-h-28 overflow-y-auto">
                  {confirmVerifyBatch.serials.map((sn) => (
                    <span
                      key={sn}
                      className="px-2 py-0.5 rounded bg-white border border-slate-200 font-mono text-[11px] text-slate-700"
                    >
                      {sn}
                    </span>
                  ))}
                </div>
              </div>

              <div className="flex justify-end gap-2 pt-2 border-t border-slate-100">
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => setConfirmVerifyBatch(null)}
                  className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-100 cursor-pointer"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={handleConfirmVerify}
                  className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-bold text-white bg-emerald-600 hover:bg-emerald-700 disabled:opacity-50 cursor-pointer"
                >
                  <CheckCircle2 size={15} />
                  {isBusy ? "Verifying..." : "Confirm & Verify Stock"}
                </button>
              </div>
            </div>
          );
        })()}
      </Modal>

      {/* Reject Modal */}
      <Modal
        isOpen={Boolean(rejectingBatch)}
        onClose={() => !rejecting && setRejectingBatch(null)}
        title="Reject Pending Inward?"
        subtitle={
          rejectingBatch
            ? `${rejectingBatch.brand} ${rejectingBatch.model} (${rejectingBatch.quantity} serials)`
            : undefined
        }
        maxWidth="md"
      >
        <form onSubmit={handleConfirmReject} className="space-y-4">
          <p className="text-xs text-slate-600">
            Rejecting discards this mobile inward submission without adding any serials or stock to inventory.
          </p>
          <div>
            <label className="block text-[11px] font-bold text-slate-600 mb-1">
              Reason (Optional)
            </label>
            <input
              type="text"
              value={rejectReason}
              onChange={(e) => setRejectReason(e.target.value)}
              placeholder="e.g. Wrong model scanned, duplicate box..."
              className="w-full px-3 py-2 text-xs bg-white border border-slate-200 rounded-xl focus:outline-none focus:border-rose-500"
            />
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              disabled={rejecting}
              onClick={() => setRejectingBatch(null)}
              className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 hover:bg-slate-100 cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={rejecting}
              className="px-4 py-2 rounded-xl text-xs font-bold text-white bg-rose-600 hover:bg-rose-700 cursor-pointer"
            >
              {rejecting ? "Rejecting..." : "Confirm Reject"}
            </button>
          </div>
        </form>
      </Modal>
    </div>
  );
};
