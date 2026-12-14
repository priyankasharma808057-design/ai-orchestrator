import { BookOpenText, Boxes, Cable, ScanText, Workflow } from "lucide-react";
import { useState } from "react";

import { cx } from "../ui";
import { AutomationTab } from "./AutomationTab";
import { ConnectorsTab } from "./ConnectorsTab";
import { DocumentsTab } from "./DocumentsTab";
import { IntegrationsTab } from "./IntegrationsTab";
import { PageShell } from "./shared";
import { VaultTab } from "./VaultTab";

const TABS = [
  ["integrations", "Integrations", Boxes],
  ["connectors", "Custom connectors", Cable],
  ["automation", "Macros and triggers", Workflow],
  ["vault", "RAG Vault", BookOpenText],
  ["documents", "Documents and OCR", ScanText],
] as const;

type Tab = (typeof TABS)[number][0];

export function MCPHub() {
  const [tab, setTab] = useState<Tab>("integrations");
  return (
    <PageShell title="MCP Hub" subtitle="Tools your workers can use, your own connectors, automations, and the local document vault.">
      <div className="flex flex-wrap gap-1 border-b border-line pb-2" role="tablist">
        {TABS.map(([id, label, Icon]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={tab === id}
            onClick={() => setTab(id)}
            className={cx("flex h-8 items-center gap-1.5 rounded-lg px-3 text-[12.5px] font-medium", tab === id ? "bg-raised text-fg ring-1 ring-line" : "text-faint hover:text-muted")}
          >
            <Icon className="size-3.5" /> {label}
          </button>
        ))}
      </div>
      {tab === "integrations" && <IntegrationsTab />}
      {tab === "connectors" && <ConnectorsTab />}
      {tab === "automation" && <AutomationTab />}
      {tab === "vault" && <VaultTab />}
      {tab === "documents" && <DocumentsTab />}
    </PageShell>
  );
}
