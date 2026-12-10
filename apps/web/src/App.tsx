import { Suspense, lazy } from "react";
import { Navigate, Route, Routes, useSearchParams } from "react-router-dom";

import { Spinner } from "@/components/primitives";
import { useAuth } from "@/lib/auth";

const CharacterPage = lazy(() =>
  import("@/features/character/CharacterPage").then((m) => ({ default: m.CharacterPage })),
);
const DailyPage = lazy(() =>
  import("@/features/daily/DailyPage").then((m) => ({ default: m.DailyPage })),
);
const InterviewPage = lazy(() =>
  import("@/features/onboarding/InterviewPage").then((m) => ({ default: m.InterviewPage })),
);
const PlanPage = lazy(() =>
  import("@/features/plan/PlanPage").then((m) => ({ default: m.PlanPage })),
);
const ProtocolPage = lazy(() =>
  import("@/features/protocol/ProtocolPage").then((m) => ({ default: m.ProtocolPage })),
);
const ReflectionPage = lazy(() =>
  import("@/features/reflection/ReflectionPage").then((m) => ({ default: m.ReflectionPage })),
);
const RitualPage = lazy(() =>
  import("@/features/ritual/RitualPage").then((m) => ({ default: m.RitualPage })),
);
const AuthPage = lazy(() => import("@/pages/AuthPage").then((m) => ({ default: m.AuthPage })));
const DashboardPage = lazy(() =>
  import("@/pages/DashboardPage").then((m) => ({ default: m.DashboardPage })),
);
const KnowledgePage = lazy(() =>
  import("@/pages/KnowledgePage").then((m) => ({ default: m.KnowledgePage })),
);
const LandingPage = lazy(() =>
  import("@/pages/LandingPage").then((m) => ({ default: m.LandingPage })),
);
const LegacyPage = lazy(() =>
  import("@/pages/LegacyPage").then((m) => ({ default: m.LegacyPage })),
);
const MentorPage = lazy(() =>
  import("@/pages/MentorPage").then((m) => ({ default: m.MentorPage })),
);
const NotFoundPage = lazy(() =>
  import("@/pages/NotFoundPage").then((m) => ({ default: m.NotFoundPage })),
);
const PersonalityPage = lazy(() =>
  import("@/pages/PersonalityPage").then((m) => ({ default: m.PersonalityPage })),
);
const SettingsPage = lazy(() =>
  import("@/pages/SettingsPage").then((m) => ({ default: m.SettingsPage })),
);

function RequireAuth({ children }: { children: React.ReactNode }) {
  const { status } = useAuth();
  if (status === "loading") return <Spinner label="Restoring your session" />;
  if (status === "signedOut") return <Navigate to="/auth" replace />;
  return <>{children}</>;
}

function AuthRoute() {
  const [params] = useSearchParams();
  return <AuthPage initialMode={params.get("mode") === "signup" ? "signup" : "signin"} />;
}

const guard = (el: React.ReactNode) => <RequireAuth>{el}</RequireAuth>;

export function App() {
  return (
    <Suspense fallback={<Spinner label="Loading" />}>
      <Routes>
        <Route path="/" element={<LandingPage />} />
        <Route path="/auth" element={<AuthRoute />} />
        <Route path="/login" element={<Navigate to="/auth" replace />} />
        <Route path="/register" element={<Navigate to="/auth?mode=signup" replace />} />

        <Route path="/onboarding" element={guard(<InterviewPage />)} />
        <Route path="/personality" element={guard(<PersonalityPage />)} />
        <Route path="/dashboard" element={guard(<DashboardPage />)} />
        <Route path="/daily" element={guard(<DailyPage />)} />
        <Route path="/today" element={<Navigate to="/daily" replace />} />
        <Route path="/plan" element={guard(<PlanPage />)} />
        <Route path="/reflection" element={guard(<ReflectionPage />)} />
        <Route path="/ritual" element={guard(<RitualPage />)} />
        <Route path="/protocol" element={guard(<ProtocolPage />)} />
        <Route path="/protocol/:id" element={guard(<ProtocolPage />)} />
        <Route path="/mentor" element={guard(<MentorPage />)} />
        <Route path="/character" element={guard(<CharacterPage />)} />
        <Route path="/knowledge" element={guard(<KnowledgePage />)} />
        <Route path="/legacy" element={guard(<LegacyPage />)} />
        <Route path="/settings" element={guard(<SettingsPage />)} />
        <Route path="*" element={<NotFoundPage />} />
      </Routes>
    </Suspense>
  );
}
