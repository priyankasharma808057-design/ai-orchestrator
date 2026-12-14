import { useState } from "react";

import { Columns } from "./Columns";
import { SidePanel } from "./SidePanel";
import { ThreadPane, type OpenedFile } from "./ThreadPane";
import { ViewerPane } from "./ViewerPane";

/** Unified Playground: thread (left), viewer (center), activity and safety (right). */
export function Playground() {
  const [opened, setOpened] = useState<OpenedFile | null>(null);
  return <Columns left={<ThreadPane onOpen={setOpened} />} center={<ViewerPane file={opened} />} right={<SidePanel />} />;
}
