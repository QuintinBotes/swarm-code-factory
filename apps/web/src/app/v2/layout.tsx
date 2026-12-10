import type { ReactNode } from "react";

import { SessionGate } from "@/components/auth/session-gate";
import { V2Shell } from "@/components/v2/v2-shell";

/** The new web shell (#620), beside the current routes. */
export default function V2Layout({ children }: { children: ReactNode }) {
  return (
    <V2Shell>
      <SessionGate>{children}</SessionGate>
    </V2Shell>
  );
}
