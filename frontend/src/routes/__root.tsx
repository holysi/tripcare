import { createRootRoute, Outlet } from "@tanstack/react-router";
import { DemoBanner } from "../components/ui/DemoBanner";

export const Route = createRootRoute({
  component: () => (
    <>
      <DemoBanner />
      <div className="mx-auto min-h-[calc(100dvh-var(--banner-h))] max-w-5xl p-6">
        <Outlet />
      </div>
    </>
  ),
});
