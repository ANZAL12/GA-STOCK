import React, { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { apiRequest } from "../api/client";
import { apiCache } from "../api/cache";
import { useWebSocket } from "../api/useWebSocket";
import { useAuth } from "../context/AuthContext";
import type {
  OverviewSummary,
  RecentActivityItem,
  SerialDetail,
} from "../types";
import { Badge } from "../components/Badge";
import {
  Barcode,
  Box,
  ArrowDownToLine,
  ArrowUpFromLine,
  ArrowDown,
  ArrowUp,
  RotateCcw,
  Clock,
  X,
  Building2,
  AlertCircle,
  AlertTriangle,
  RefreshCw,
  Zap,
  Search,
  CloudUpload,
  CheckCircle2,
  ChevronRight,
  ArrowRight,
} from "lucide-react";

export const OverviewPage: React.FC = () => {
  const navigate = useNavigate();
  const { isAdmin } = useAuth();
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const [summary, setSummary] = useState<OverviewSummary | null>(
    () => apiCache.get<OverviewSummary>("/reports/overview") || null
  );
  const [recentActivity, setRecentActivity] = useState<RecentActivityItem[]>(
    () => apiCache.get<RecentActivityItem[]>("/reports/recent-activity?limit=10") || []
  );
  const [loading, setLoading] = useState(
    () => !apiCache.hasValid("/reports/overview")
  );
  const [refreshing, setRefreshing] = useState(false);
  const [now, setNow] = useState<Date>(() => new Date());

  // Serial number search state
  const [searchQuery, setSearchQuery] = useState("");
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchResult, setSearchResult] = useState<SerialDetail | null>(null);
  const [searchError, setSearchError] = useState<string | null>(null);

  const fetchOverviewData = async (force = false) => {
    if (force) setRefreshing(true);
    try {
      const [sum, activity] = await Promise.all([
        apiRequest<OverviewSummary>("/reports/overview", { forceRefresh: force }),
        apiRequest<RecentActivityItem[]>("/reports/recent-activity?limit=10", {
          forceRefresh: force,
        }),
      ]);
      setSummary(sum);
      setRecentActivity(activity);
    } catch (err) {
      console.error(err);
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  };

  useEffect(() => {
    fetchOverviewData();
    const timer = setInterval(() => setNow(new Date()), 30_000);
    return () => clearInterval(timer);
  }, []);

  useWebSocket((event) => {
    if (
      event === "stock_updated" ||
      event === "inward_pending" ||
      event === "inward_verified" ||
      event === "product_created" ||
      event === "product_updated" ||
      event === "product_deleted" ||
      event === "serial_registered" ||
      event === "serial_updated" ||
      event === "serial_deleted"
    ) {
      fetchOverviewData(true);
    }
  });

  const lookupSerial = async (serialValue: string) => {
    const query = serialValue.trim();
    if (!query) return;

    setSearchLoading(true);
    setSearchError(null);
    setSearchResult(null);

    try {
      const res = await apiRequest<SerialDetail>(
        `/serials/lookup?serial_number=${encodeURIComponent(query)}`,
        { cache: false }
      );
      setSearchResult(res);
    } catch (err: any) {
      setSearchError(err.message || "Serial number not found.");
    } finally {
      setSearchLoading(false);
    }
  };

  const handleSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    await lookupSerial(searchQuery);
  };

  const clearSearch = () => {
    setSearchQuery("");
    setSearchResult(null);
    setSearchError(null);
  };

  const focusSerialSearch = () => {
    searchInputRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
    setTimeout(() => {
      searchInputRef.current?.focus();
    }, 200);
  };

  const formattedLiveTime = useMemo(() => {
    const datePart = now.toLocaleDateString("en-GB", {
      day: "2-digit",
      month: "short",
      year: "numeric",
    });
    const timePart = now.toLocaleTimeString("en-US", {
      hour: "numeric",
      minute: "2-digit",
      hour12: true,
    });
    return `${datePart}, ${timePart}`;
  }, [now]);

  const formatActivityTime = (iso: string) => {
    const dt = new Date(iso);
    const isSameDay =
      dt.getFullYear() === now.getFullYear() &&
      dt.getMonth() === now.getMonth() &&
      dt.getDate() === now.getDate();

    const timeStr = dt.toLocaleTimeString("en-US", {
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
    });
    if (isSameDay) return timeStr;

    const dateStr = dt.toLocaleDateString("en-GB", {
      day: "2-digit",
      month: "short",
    });
    return `${dateStr}, ${timeStr}`;
  };

  const alertItems = useMemo(() => {
    const att = summary?.needs_attention;
    if (!att) return [];

    const items: Array<{
      id: string;
      title: string;
      description: string;
      badge: string;
      dotColor: string;
      badgeClass: string;
      to: string;
    }> = [];

    if (att.flagged_outward_reviews > 0) {
      items.push({
        id: "flagged",
        title: "Flagged Dispatch Review",
        description: `${att.flagged_outward_reviews} dispatch${
          att.flagged_outward_reviews > 1 ? "es" : ""
        } flagged for verification`,
        badge: `${att.flagged_outward_reviews} flagged`,
        dotColor: "bg-rose-500",
        badgeClass: "bg-rose-50 text-rose-600 border-rose-200/80",
        to: "/reports?tab=stock-out&filter=flagged",
      });
    }

    if (att.damaged_units > 0) {
      items.push({
        id: "damaged",
        title: "Damaged Units",
        description: `${att.damaged_units} unit${
          att.damaged_units > 1 ? "s" : ""
        } marked as damaged`,
        badge: `${att.damaged_units} unit${att.damaged_units > 1 ? "s" : ""}`,
        dotColor: "bg-rose-500",
        badgeClass: "bg-rose-50 text-rose-600 border-rose-200/80",
        to: "/reports?tab=damaged",
      });
    }

    if (att.under_repair_units > 0) {
      items.push({
        id: "repair",
        title: "Under Repair",
        description: `${att.under_repair_units} unit${
          att.under_repair_units > 1 ? "s" : ""
        } currently under repair`,
        badge: `${att.under_repair_units} repair`,
        dotColor: "bg-indigo-500",
        badgeClass: "bg-indigo-50 text-indigo-600 border-indigo-200/80",
        to: "/reports?tab=damaged",
      });
    }

    if (att.pending_devices > 0 && isAdmin) {
      items.push({
        id: "devices",
        title: "Pending Device Approval",
        description: `${att.pending_devices} scanner phone${
          att.pending_devices > 1 ? "s" : ""
        } awaiting approval`,
        badge: `${att.pending_devices} pending`,
        dotColor: "bg-amber-500",
        badgeClass: "bg-amber-50 text-amber-700 border-amber-200/80",
        to: "/devices",
      });
    }

    if ((att.pending_inward_verifications ?? 0) > 0 && isAdmin) {
      const cnt = att.pending_inward_verifications ?? 0;
      items.unshift({
        id: "pending-inward",
        title: "Pending Mobile Inward Verification",
        description: `${cnt} mobile inward batch${cnt > 1 ? "es" : ""} awaiting Admin approval before stock updates`,
        badge: `${cnt} to verify`,
        dotColor: "bg-indigo-600",
        badgeClass: "bg-indigo-50 text-indigo-700 border-indigo-200/80",
        to: "/inward-verify",
      });
    }

    if (att.out_of_stock_models > 0) {
      items.push({
        id: "oos",
        title: "Out of Stock Models",
        description: `${att.out_of_stock_models} active model${
          att.out_of_stock_models > 1 ? "s" : ""
        } have 0 stock left`,
        badge: `${att.out_of_stock_models} model${att.out_of_stock_models > 1 ? "s" : ""}`,
        dotColor: "bg-amber-500",
        badgeClass: "bg-amber-50 text-amber-700 border-amber-200/80",
        to: "/stock?filter=oos",
      });
    }

    return items;
  }, [summary, isAdmin]);

  return (
    <div className="space-y-6 animate-fade-in pb-12">
      {/* 1. Header Row */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="space-y-1">
          <p className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
            Warehouse Overview
          </p>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-slate-900">
            Warehouse Overview
          </h1>
          <p className="text-xs text-slate-500">
            Daily warehouse operations at a glance
          </p>
        </div>

        <div className="flex items-center gap-2 self-start sm:self-center">
          <div className="inline-flex items-center gap-2 px-3.5 py-1.5 rounded-full bg-white border border-slate-200/90 shadow-2xs text-xs font-medium text-slate-600">
            <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse" />
            <span>Live • {formattedLiveTime}</span>
          </div>
          <button
            type="button"
            onClick={() => fetchOverviewData(true)}
            disabled={refreshing}
            title="Refresh overview"
            className="p-2 rounded-xl bg-white border border-slate-200/90 shadow-2xs text-slate-600 hover:text-[#3C3489] hover:border-indigo-200 transition-colors cursor-pointer disabled:opacity-60"
          >
            <RefreshCw
              size={15}
              className={refreshing ? "animate-spin text-[#3C3489]" : ""}
            />
          </button>
        </div>
      </div>

      {/* 2. Top 3 KPI Summary Cards */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        {/* Tracked Items */}
        <div className="relative overflow-hidden rounded-2xl border border-indigo-100/90 bg-gradient-to-br from-[#F4F6FF] via-[#F0F3FF] to-[#E9EDFF] px-6 py-5 shadow-2xs flex items-center gap-4">
          <div className="w-12 h-12 rounded-xl bg-white/85 border border-indigo-200/70 flex items-center justify-center text-[#3C3489] shrink-0 shadow-2xs">
            <Box size={22} />
          </div>
          <div>
            <div className="text-2xl sm:text-3xl font-bold tracking-tight text-slate-900 leading-none">
              {loading
                ? "..."
                : (summary?.tracked_items_on_shelves ?? 0).toLocaleString()}
            </div>
            <p className="text-xs font-medium text-slate-500 mt-1.5">
              Tracked Items
            </p>
          </div>
        </div>

        {/* Received Today */}
        <div className="relative overflow-hidden rounded-2xl border border-emerald-100/90 bg-gradient-to-br from-[#EEFBF4] via-[#E8F9F0] to-[#DFF5E9] px-6 py-5 shadow-2xs flex items-center gap-4">
          <div className="w-12 h-12 rounded-xl bg-white/85 border border-emerald-200/70 flex items-center justify-center text-emerald-600 shrink-0 shadow-2xs">
            <ArrowDownToLine size={22} />
          </div>
          <div>
            <div className="text-2xl sm:text-3xl font-bold tracking-tight text-slate-900 leading-none">
              {loading ? "..." : (summary?.inward_today ?? 0).toLocaleString()}
            </div>
            <p className="text-xs font-medium text-slate-500 mt-1.5">
              Received Today
            </p>
          </div>
        </div>

        {/* Dispatched Today */}
        <div className="relative overflow-hidden rounded-2xl border border-amber-100/90 bg-gradient-to-br from-[#FFF8EE] via-[#FFF4E5] to-[#FFEDD6] px-6 py-5 shadow-2xs flex items-center gap-4">
          <div className="w-12 h-12 rounded-xl bg-white/85 border border-amber-200/70 flex items-center justify-center text-amber-600 shrink-0 shadow-2xs">
            <ArrowUpFromLine size={22} />
          </div>
          <div>
            <div className="text-2xl sm:text-3xl font-bold tracking-tight text-slate-900 leading-none">
              {loading ? "..." : (summary?.outward_today ?? 0).toLocaleString()}
            </div>
            <p className="text-xs font-medium text-slate-500 mt-1.5">
              Dispatched Today
            </p>
          </div>
        </div>
      </div>

      {/* 3. Centered Serial Number Search Bar */}
      <div className="max-w-2xl mx-auto space-y-3 py-1">
        <form onSubmit={handleSearch} className="relative">
          <div className="absolute inset-y-0 left-0 pl-4 flex items-center pointer-events-none text-slate-400">
            <Barcode size={19} />
          </div>
          <input
            ref={searchInputRef}
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search by serial number (e.g. SMTV004512)..."
            className="w-full pl-11 pr-28 py-3 text-sm rounded-2xl border border-slate-200/90 bg-white shadow-sm focus:outline-none focus:ring-2 focus:ring-[#3C3489]/20 focus:border-[#3C3489] transition-all text-slate-800 placeholder-slate-400"
          />
          <div className="absolute inset-y-0 right-0 pr-2 flex items-center gap-1">
            {searchQuery && (
              <button
                type="button"
                onClick={clearSearch}
                title="Clear search"
                className="p-1.5 rounded-lg text-slate-400 hover:text-slate-600 hover:bg-slate-100 transition-colors cursor-pointer"
              >
                <X size={16} />
              </button>
            )}
            <button
              type="submit"
              disabled={searchLoading || !searchQuery.trim()}
              className="px-4 py-1.5 rounded-xl bg-[#3C3489] text-white text-xs font-medium hover:bg-[#312B72] transition-colors disabled:opacity-50 cursor-pointer"
            >
              {searchLoading ? "Searching..." : "Search"}
            </button>
          </div>
        </form>

        {searchError && (
          <div className="p-4 bg-white border border-rose-200 rounded-2xl shadow-sm flex items-center justify-between gap-3 text-rose-700 text-xs">
            <div className="flex items-center gap-2.5">
              <AlertCircle size={16} className="text-rose-500 shrink-0" />
              <span>{searchError}</span>
            </div>
            <button
              type="button"
              onClick={clearSearch}
              className="text-slate-400 hover:text-slate-600 cursor-pointer"
            >
              <X size={14} />
            </button>
          </div>
        )}

        {searchResult && (
          <div className="bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-4 animate-fade-in">
            <div className="flex items-start justify-between gap-4">
              <div>
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="font-mono font-bold text-base text-slate-900">
                    {searchResult.serial_number}
                  </span>
                  {searchResult.unit_type &&
                    ["indoor", "outdoor"].includes(
                      searchResult.unit_type.toLowerCase()
                    ) && (
                      <span
                        className={`text-xs font-semibold ${
                          searchResult.unit_type.toLowerCase() === "indoor"
                            ? "text-indigo-600"
                            : "text-teal-600"
                        }`}
                      >
                        (
                        {searchResult.unit_type.charAt(0).toUpperCase() +
                          searchResult.unit_type.slice(1).toLowerCase()}
                        )
                      </span>
                    )}
                  <Badge label={searchResult.status_label} />
                  <Badge
                    label={
                      searchResult.is_tracked ? "Matched" : "Recorded only"
                    }
                    variant={
                      searchResult.is_tracked ? "matched" : "unmatched"
                    }
                  />
                </div>
                <p className="text-sm font-medium text-slate-700 mt-1">
                  {searchResult.product_name}
                </p>
                <p className="text-xs text-slate-400">
                  {searchResult.brand} • {searchResult.model}
                </p>
              </div>

              <div className="flex items-start gap-3">
                {searchResult.last_shop_name && (
                  <div className="text-right">
                    <span className="text-[11px] uppercase font-semibold text-slate-400 block">
                      Dispatched To
                    </span>
                    <span className="text-xs font-medium text-slate-800 flex items-center gap-1 mt-0.5 justify-end">
                      <Building2 size={13} className="text-slate-400" />
                      {searchResult.last_shop_name}
                      {searchResult.last_shop_city
                        ? ` (${searchResult.last_shop_city})`
                        : ""}
                    </span>
                  </div>
                )}
                <button
                  type="button"
                  onClick={clearSearch}
                  title="Close result"
                  className="p-1 rounded-lg text-slate-400 hover:text-slate-600 hover:bg-slate-100 transition-colors cursor-pointer"
                >
                  <X size={15} />
                </button>
              </div>
            </div>

            <div className="border-t border-slate-100 pt-3">
              <span className="text-[11px] uppercase tracking-wider font-semibold text-slate-400 block mb-2.5">
                Serial History Timeline
              </span>
              <div className="space-y-2 max-h-48 overflow-y-auto pr-2">
                {searchResult.history.map((h) => (
                  <div
                    key={h.id}
                    className="flex items-start justify-between text-xs py-1 border-b border-slate-50 last:border-0"
                  >
                    <div className="space-y-0.5">
                      <div className="flex items-center gap-2">
                        <span className="font-medium text-slate-800 capitalize">
                          {h.action.replace(/_/g, " ")}
                        </span>
                        {h.shop_name && (
                          <span className="text-slate-500">
                            → {h.shop_name}
                          </span>
                        )}
                      </div>
                      {h.remarks && (
                        <p className="text-[11px] text-slate-500">
                          {h.remarks}
                        </p>
                      )}
                    </div>
                    <div className="text-right shrink-0 text-slate-400 text-[11px]">
                      <div>
                        {new Date(h.created_at).toLocaleDateString("en-IN", {
                          month: "short",
                          day: "numeric",
                          year: "numeric",
                        })}
                      </div>
                      <div className="text-[10px] text-slate-400">
                        {h.user_name}
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* 4. Recent Stock Activity Card (Latest 10) */}
      <div className="bg-white border border-slate-200/90 rounded-2xl shadow-2xs overflow-hidden">
        <div className="px-6 py-4 border-b border-slate-100 flex items-center justify-between">
          <h2 className="text-sm font-bold text-slate-900 flex items-center gap-2">
            <Clock size={16} className="text-[#3C3489]" />
            <span>Recent Stock Activity</span>
          </h2>
          <Link
            to="/serials"
            className="text-xs font-medium text-slate-500 hover:text-[#3C3489] flex items-center gap-1 transition-colors"
          >
            <span>Latest 10</span>
            <ChevronRight size={14} />
          </Link>
        </div>

        {recentActivity.length === 0 ? (
          <div className="px-6 py-10 text-center text-xs text-slate-400">
            No recent stock activity recorded yet.
          </div>
        ) : (
          <div className="divide-y divide-slate-100">
            {recentActivity.map((act) => {
              const iconConfig = {
                green: {
                  bg: "bg-emerald-50 border-emerald-200/70 text-emerald-600",
                  dot: "bg-emerald-500",
                  Icon: ArrowDown,
                },
                amber: {
                  bg: "bg-amber-50 border-amber-200/70 text-amber-600",
                  dot: "bg-amber-500",
                  Icon: ArrowUp,
                },
                indigo: {
                  bg: "bg-indigo-50 border-indigo-200/70 text-indigo-600",
                  dot: "bg-indigo-500",
                  Icon: RotateCcw,
                },
                red: {
                  bg: "bg-rose-50 border-rose-200/70 text-rose-600",
                  dot: "bg-rose-500",
                  Icon: AlertCircle,
                },
              }[act.dot_color];

              const Icon = iconConfig.Icon;
              const modelLabel = act.model || act.product_name;

              return (
                <button
                  key={act.id}
                  type="button"
                  onClick={() => {
                    setSearchQuery(act.serial_number);
                    void lookupSerial(act.serial_number);
                    focusSerialSearch();
                  }}
                  className="w-full text-left px-6 py-3.5 flex items-center justify-between gap-4 hover:bg-slate-50/80 transition-colors cursor-pointer"
                >
                  <div className="flex items-center gap-3.5 min-w-0">
                    <div
                      className={`w-8 h-8 rounded-full border flex items-center justify-center shrink-0 ${iconConfig.bg}`}
                    >
                      <Icon size={14} />
                    </div>
                    <div className="min-w-0">
                      <p className="text-xs font-bold text-slate-900 truncate">
                        {act.title}
                      </p>
                      <p className="text-[11px] text-slate-500 truncate mt-0.5">
                        Serial: <span className="font-mono text-slate-700">{act.serial_number}</span>
                        {" • "}Model: {modelLabel}
                        {act.shop_name ? ` • To: ${act.shop_name}` : ""}
                      </p>
                    </div>
                  </div>

                  <div className="flex items-center gap-2.5 shrink-0">
                    <span className="text-[11px] font-medium text-slate-500">
                      {formatActivityTime(act.timestamp)}
                    </span>
                    <span className={`w-2 h-2 rounded-full ${iconConfig.dot}`} />
                  </div>
                </button>
              );
            })}
          </div>
        )}

        <div className="px-6 py-3 border-t border-slate-100 bg-slate-50/40 text-center">
          <Link
            to="/serials"
            className="inline-flex items-center gap-1.5 text-xs font-semibold text-[#3C3489] hover:text-[#2a2468] transition-colors"
          >
            <span>View All Activity</span>
            <ArrowRight size={13} />
          </Link>
        </div>
      </div>

      {/* 5. Bottom Two-Column Section: Warehouse Alerts + Quick Actions */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-stretch">
        {/* Left: Warehouse Alerts */}
        <div className="bg-white border border-slate-200/90 rounded-2xl shadow-2xs flex flex-col overflow-hidden">
          <div className="px-6 py-4 border-b border-slate-100 flex items-center justify-between">
            <div>
              <div className="flex items-center gap-2">
                <AlertTriangle size={16} className="text-rose-500" />
                <h2 className="text-sm font-bold text-slate-900">
                  Warehouse Alerts
                </h2>
                <span
                  className={`text-[11px] font-bold px-2 py-0.5 rounded-full ${
                    alertItems.length > 0
                      ? "bg-rose-100 text-rose-700"
                      : "bg-emerald-100 text-emerald-700"
                  }`}
                >
                  {alertItems.length}
                </span>
              </div>
              <p className="text-[11px] text-slate-400 mt-0.5 ml-6">
                Items requiring attention
              </p>
            </div>
          </div>

          <div className="flex-1 divide-y divide-slate-100">
            {alertItems.length === 0 ? (
              <div className="px-6 py-8 flex items-center justify-center gap-2 text-xs font-medium text-emerald-700">
                <CheckCircle2 size={16} className="text-emerald-600" />
                <span>All clear — no items requiring attention</span>
              </div>
            ) : (
              alertItems.map((item) => (
                <Link
                  key={item.id}
                  to={item.to}
                  className="px-6 py-3.5 flex items-center justify-between gap-4 hover:bg-slate-50/80 transition-colors"
                >
                  <div className="flex items-start gap-3 min-w-0">
                    <span
                      className={`w-2 h-2 rounded-full mt-1.5 shrink-0 ${item.dotColor}`}
                    />
                    <div className="min-w-0">
                      <p className="text-xs font-bold text-slate-900 truncate">
                        {item.title}
                      </p>
                      <p className="text-[11px] text-slate-500 truncate mt-0.5">
                        {item.description}
                      </p>
                    </div>
                  </div>
                  <span
                    className={`text-[11px] font-semibold px-2.5 py-0.5 rounded-full border shrink-0 ${item.badgeClass}`}
                  >
                    {item.badge}
                  </span>
                </Link>
              ))
            )}
          </div>

          <div className="px-6 py-3 border-t border-slate-100 bg-slate-50/40 text-center">
            <Link
              to="/reports?tab=damaged"
              className="inline-flex items-center gap-1.5 text-xs font-semibold text-[#3C3489] hover:text-[#2a2468] transition-colors"
            >
              <span>View All Alerts</span>
              <ArrowRight size={13} />
            </Link>
          </div>
        </div>

        {/* Right: Quick Actions (Dispatch Stock removed) */}
        <div className="bg-white border border-slate-200/90 rounded-2xl shadow-2xs p-6 flex flex-col justify-between gap-4">
          <div>
            <div className="flex items-center gap-2">
              <Zap size={16} className="text-[#3C3489]" />
              <h2 className="text-sm font-bold text-slate-900">Quick Actions</h2>
            </div>
            <p className="text-[11px] text-slate-400 mt-0.5 ml-6">
              Frequently used operations
            </p>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <button
              type="button"
              onClick={() => navigate("/stock")}
              className="rounded-xl border border-indigo-100 bg-[#F3F6FF] hover:bg-[#EAEFFF] px-4 py-5 flex flex-col items-center justify-center gap-2.5 transition-colors cursor-pointer group"
            >
              <div className="w-10 h-10 rounded-xl bg-white/90 border border-indigo-200/60 flex items-center justify-center text-[#3C3489] shadow-2xs group-hover:scale-105 transition-transform">
                <Box size={19} />
              </div>
              <span className="text-xs font-semibold text-slate-800 text-center">
                Receive Stock
              </span>
            </button>

            <button
              type="button"
              onClick={focusSerialSearch}
              className="rounded-xl border border-sky-100 bg-[#F0F7FF] hover:bg-[#E4F1FF] px-4 py-5 flex flex-col items-center justify-center gap-2.5 transition-colors cursor-pointer group"
            >
              <div className="w-10 h-10 rounded-xl bg-white/90 border border-sky-200/60 flex items-center justify-center text-sky-600 shadow-2xs group-hover:scale-105 transition-transform">
                <Search size={19} />
              </div>
              <span className="text-xs font-semibold text-slate-800 text-center">
                Search Serial
              </span>
            </button>

            <button
              type="button"
              onClick={() => navigate(isAdmin ? "/import-serials" : "/serials")}
              className="rounded-xl border border-cyan-100 bg-[#ECFBFA] hover:bg-[#DFF7F5] px-4 py-5 flex flex-col items-center justify-center gap-2.5 transition-colors cursor-pointer group"
            >
              <div className="w-10 h-10 rounded-xl bg-white/90 border border-cyan-200/60 flex items-center justify-center text-cyan-600 shadow-2xs group-hover:scale-105 transition-transform">
                <CloudUpload size={19} />
              </div>
              <span className="text-xs font-semibold text-slate-800 text-center">
                {isAdmin ? "Import Serials" : "All Serials"}
              </span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
