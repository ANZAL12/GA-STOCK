import React, { Suspense, lazy } from "react";
import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import { AuthProvider } from "./context/AuthContext";
import { ProtectedLayout } from "./components/ProtectedRoute";
import { StartupIntro } from "./components/StartupIntro";

const LoginPage = lazy(() => import("./pages/LoginPage").then(m => ({ default: m.LoginPage })));
const OverviewPage = lazy(() => import("./pages/OverviewPage").then(m => ({ default: m.OverviewPage })));
const StockPage = lazy(() => import("./pages/StockPage").then(m => ({ default: m.StockPage })));
const SerialsPage = lazy(() => import("./pages/SerialsPage").then(m => ({ default: m.SerialsPage })));
const ShopsPage = lazy(() => import("./pages/ShopsPage").then(m => ({ default: m.ShopsPage })));
const BillsPage = lazy(() => import("./pages/BillsPage").then(m => ({ default: m.BillsPage })));
const ReportsPage = lazy(() => import("./pages/ReportsPage").then(m => ({ default: m.ReportsPage })));
const UsersPage = lazy(() => import("./pages/UsersPage").then(m => ({ default: m.UsersPage })));
const DevicesPage = lazy(() => import("./pages/DevicesPage").then(m => ({ default: m.DevicesPage })));
const InwardVerificationPage = lazy(() => import("./pages/InwardVerificationPage").then(m => ({ default: m.InwardVerificationPage })));
const ImportSerialsPage = lazy(() => import("./pages/ImportSerialsPage").then(m => ({ default: m.ImportSerialsPage })));
const SettingsPage = lazy(() => import("./pages/SettingsPage").then(m => ({ default: m.SettingsPage })));
const BackupPage = lazy(() => import("./pages/BackupPage").then(m => ({ default: m.BackupPage })));

const PageLoadingFallback: React.FC = () => (
  <div className="flex items-center justify-center min-h-[60vh]">
    <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-indigo-600"></div>
  </div>
);

export const App: React.FC = () => {
  return (
    <AuthProvider>
      <StartupIntro />
      <BrowserRouter>
        <Suspense fallback={<PageLoadingFallback />}>
          <Routes>
            <Route path="/login" element={<LoginPage />} />

            {/* Protected Routes (Staff and Admin) */}
            <Route element={<ProtectedLayout />}>
              <Route path="/" element={<OverviewPage />} />
              <Route path="/stock" element={<StockPage />} />
              <Route path="/serials" element={<SerialsPage />} />
              <Route path="/shops" element={<ShopsPage />} />
              <Route path="/bills" element={<BillsPage />} />
              <Route path="/reports" element={<ReportsPage />} />
            </Route>

            {/* Admin-only Routes */}
            <Route element={<ProtectedLayout requireAdmin={true} />}>
              <Route path="/import-serials" element={<ImportSerialsPage />} />
              <Route path="/inward-verify" element={<InwardVerificationPage />} />
              <Route path="/users" element={<UsersPage />} />
              <Route path="/devices" element={<DevicesPage />} />
              <Route path="/settings" element={<SettingsPage />} />
              <Route path="/backup" element={<BackupPage />} />
            </Route>

            {/* Fallback */}
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense>
      </BrowserRouter>
    </AuthProvider>
  );
};

export default App;