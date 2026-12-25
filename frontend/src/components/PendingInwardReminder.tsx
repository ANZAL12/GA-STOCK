import React, { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { AlertTriangle, Bell, BellRing, ClipboardCheck, Clock } from "lucide-react";
import { apiRequest } from "../api/client";
import { useWebSocket } from "../api/useWebSocket";
import { useAuth } from "../context/AuthContext";
import { Modal } from "./Modal";
import type { InwardBatchItem } from "../types";

const REMINDER_INTERVAL_MS = 5 * 60 * 1000; // 5 minutes

export const PendingInwardReminder: React.FC = () => {
  const { isAdmin, user } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();

  const [pendingBatches, setPendingBatches] = useState<InwardBatchItem[]>([]);
  const [isPopupOpen, setIsPopupOpen] = useState(false);
  const [notifPermission, setNotifPermission] = useState<NotificationPermission | "unsupported">(
    typeof window !== "undefined" && "Notification" in window ? Notification.permission : "unsupported"
  );

  const lastPopupAtRef = useRef<number>(0);
  const locationRef = useRef(location.pathname);
  locationRef.current = location.pathname;

  const fireDesktopNotification = useCallback(
    (batches: InwardBatchItem[], isNewArrival = false) => {
      if (typeof window === "undefined" || !("Notification" in window)) return;
      if (Notification.permission !== "granted") return;

      const totalSerials = batches.reduce((sum, b) => sum + (b.quantity || 0), 0);
      const title = isNewArrival
        ? "New Mobile Inward Submitted"
        : `${batches.length} Inward Batch${batches.length > 1 ? "es" : ""} Unverified`;
      const topModels = batches
        .slice(0, 2)
        .map((b) => `${b.model} (${b.quantity})`)
        .join(", ");
      const more = batches.length > 2 ? ` +${batches.length - 2} more` : "";
      const body = `${totalSerials} serial(s) awaiting Admin verification: ${topModels}${more}`;

      try {
        const notification = new Notification(title, {
          body,
          tag: "ga-pending-inward-reminder",
          renotify: true,
        } as NotificationOptions);
        notification.onclick = () => {
          window.focus();
          setIsPopupOpen(false);
          navigate("/inward-verify");
          notification.close();
        };
      } catch {
        // Ignore browsers blocking Notification constructor directly
      }
    },
    [navigate]
  );

  const checkPending = useCallback(
    async (options: { showPopup?: boolean; notifyDesktop?: boolean; isNewArrival?: boolean } = {}) => {
      if (!isAdmin || !user) return;
      try {
        const data = await apiRequest<InwardBatchItem[]>("/inward/pending", {
          cache: false,
          forceRefresh: true,
        });
        setPendingBatches(data);

        if (data.length === 0) {
          setIsPopupOpen(false);
          return;
        }

        if (options.notifyDesktop) {
          fireDesktopNotification(data, Boolean(options.isNewArrival));
        }

        if (options.showPopup && locationRef.current !== "/inward-verify") {
          lastPopupAtRef.current = Date.now();
          setIsPopupOpen(true);
        }
      } catch {
        // Silently ignore transient polling errors
      }
    },
    [isAdmin, user, fireDesktopNotification]
  );

  // Initial check + 5-minute periodic reminder loop
  useEffect(() => {
    if (!isAdmin || !user) {
      setPendingBatches([]);
      setIsPopupOpen(false);
      return;
    }

    // Check shortly after login/mount and pop up if unverified inwards exist
    const initialTimer = setTimeout(() => {
      checkPending({ showPopup: true, notifyDesktop: true });
    }, 1500);

    // Every 5 minutes: check and show notification + popup if anything remains unverified
    const interval = setInterval(() => {
      checkPending({ showPopup: true, notifyDesktop: true });
    }, REMINDER_INTERVAL_MS);

    return () => {
      clearTimeout(initialTimer);
      clearInterval(interval);
    };
  }, [isAdmin, user, checkPending]);

  // Instant update on WebSocket inward events
  useWebSocket((event) => {
    if (!isAdmin || !user) return;
    if (event === "inward_pending") {
      checkPending({ showPopup: true, notifyDesktop: true, isNewArrival: true });
    } else if (event === "inward_verified") {
      checkPending({ showPopup: false, notifyDesktop: false });
    }
  });

  // Auto-close reminder popup if user navigates onto Verify Inward page
  useEffect(() => {
    if (location.pathname === "/inward-verify" && isPopupOpen) {
      setIsPopupOpen(false);
    }
  }, [location.pathname, isPopupOpen]);

  const requestDesktopNotifications = async () => {
    if (typeof window === "undefined" || !("Notification" in window)) return;
    try {
      const perm = await Notification.requestPermission();
      setNotifPermission(perm);
      if (perm === "granted" && pendingBatches.length > 0) {
        fireDesktopNotification(pendingBatches, false);
      }
    } catch {
      // ignore
    }
  };

  if (!isAdmin || !user || pendingBatches.length === 0) {
    return null;
  }

  const totalSerials = pendingBatches.reduce((sum, b) => sum + (b.quantity || 0), 0);

  return (
    <Modal
      isOpen={isPopupOpen}
      onClose={() => setIsPopupOpen(false)}
      title="Unverified Mobile Inwards Waiting"
      subtitle="Reminder pops up every 5 minutes until all mobile inward submissions are verified or rejected."
      maxWidth="lg"
    >
      <div className="space-y-4">
        {/* Alert Banner */}
        <div className="flex items-start gap-3 p-3.5 rounded-xl bg-amber-50 border border-amber-200 text-amber-900">
          <div className="p-2 rounded-lg bg-amber-100 text-amber-700 shrink-0">
            <BellRing size={18} />
          </div>
          <div className="text-xs space-y-1 flex-1">
            <div className="font-bold text-sm">
              {pendingBatches.length} inward batch{pendingBatches.length > 1 ? "es" : ""} ({totalSerials} serial
              {totalSerials > 1 ? "s" : ""}) awaiting Admin verification
            </div>
            <p className="text-amber-800/90">
              Godown stock and serial records will not update until you verify them.
            </p>
          </div>
        </div>

        {/* Desktop Notification Opt-In Prompt if not yet granted */}
        {notifPermission === "default" && (
          <div className="flex items-center justify-between gap-3 px-3.5 py-2.5 rounded-xl bg-indigo-50 border border-indigo-200 text-xs text-indigo-900">
            <div className="flex items-center gap-2">
              <Bell size={14} className="text-indigo-600 shrink-0" />
              <span>Enable browser notifications to get desktop alerts every 5 minutes too.</span>
            </div>
            <button
              type="button"
              onClick={requestDesktopNotifications}
              className="px-2.5 py-1 rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white font-bold shrink-0 cursor-pointer"
            >
              Enable Alerts
            </button>
          </div>
        )}

        {/* Pending Batch Preview List */}
        <div className="max-h-56 overflow-y-auto divide-y divide-slate-100 border border-slate-200 rounded-xl bg-white">
          {pendingBatches.slice(0, 6).map((b) => (
            <div key={b.id} className="px-3.5 py-2.5 flex items-center justify-between gap-3 text-xs">
              <div className="min-w-0">
                <div className="font-bold text-slate-900 break-words flex flex-wrap items-center gap-1.5">
                  <span>{b.model}</span>
                  {b.product_source === "MANUAL" && (
                    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px] font-bold">
                      <AlertTriangle size={10} />
                      Manual Model
                    </span>
                  )}
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5">
                  By {b.received_by_name}
                  {b.device_label ? ` (${b.device_label})` : ""} •{" "}
                  {new Date(b.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                </div>
              </div>
              <span className="px-2 py-1 rounded-lg bg-slate-100 text-slate-700 font-bold shrink-0">
                {b.quantity} serial{b.quantity === 1 ? "" : "s"}
              </span>
            </div>
          ))}
          {pendingBatches.length > 6 && (
            <div className="px-3.5 py-2 text-[11px] text-center text-slate-500 bg-slate-50 font-medium">
              +{pendingBatches.length - 6} more batch(es) awaiting review
            </div>
          )}
        </div>

        {/* Footer Actions */}
        <div className="flex flex-wrap items-center justify-end gap-2 pt-2 border-t border-slate-100">
          <button
            type="button"
            onClick={() => setIsPopupOpen(false)}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 bg-slate-100 hover:bg-slate-200 transition-colors cursor-pointer"
          >
            <Clock size={14} />
            Remind in 5 mins
          </button>
          <button
            type="button"
            onClick={() => {
              setIsPopupOpen(false);
              navigate("/inward-verify");
            }}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-bold text-white bg-indigo-600 hover:bg-indigo-700 shadow-xs transition-colors cursor-pointer"
          >
            <ClipboardCheck size={15} />
            Verify Now
          </button>
        </div>
      </div>
    </Modal>
  );
};
