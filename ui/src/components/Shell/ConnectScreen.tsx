import { motion } from "framer-motion";
import { AlertTriangle, Loader2, PlugZap } from "lucide-react";
import { useState, type FormEvent } from "react";

import { saveBrowserConnection } from "../../lib/engine";
import type { EngineInfo } from "../../lib/types";
import { Button } from "../ui";

/** Shown while the engine boots, when it fails, and (browser dev only) to enter port + token. */
export function ConnectScreen({ info, onConnect }: { info: EngineInfo; onConnect: (i: EngineInfo) => void }) {
  const [port, setPort] = useState("");
  const [token, setToken] = useState("");
  const browser = info.status === "failed" && info.error === "browser";

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const n = Number(port);
    if (Number.isInteger(n) && n > 0 && token.trim()) onConnect(saveBrowserConnection(n, token.trim()));
  };

  return (
    <div className="grid h-full place-items-center bg-canvas p-6">
      <motion.div
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        className="w-full max-w-md rounded-2xl border border-line bg-card p-7 shadow-2xl shadow-black/30 overflow-hidden"
      >
        {info.status === "starting" && (
          <div className="flex items-center gap-3">
            <Loader2 className="size-5 animate-spin text-accent" />
            <div>
              <div className="text-[15px] font-semibold">Starting the local engine</div>
              <div className="mt-0.5 text-[12.5px] text-muted">Opening the database and safety layer.</div>
            </div>
          </div>
        )}

        {info.status === "failed" && !browser && (
          <div className="flex gap-3">
            <AlertTriangle className="mt-0.5 size-5 shrink-0 text-danger" />
            <div className="min-w-0">
              <div className="text-[15px] font-semibold">The engine could not start</div>
              <p className="selectable mt-2 text-[12.5px] leading-relaxed break-words text-muted">{info.error}</p>
              <p className="mt-3 text-[12px] text-faint">Details are in data/logs/engine.log next to the app.</p>
            </div>
          </div>
        )}

        {browser && (
          <form onSubmit={submit} className="space-y-4">
            <div className="flex items-center gap-3">
              <PlugZap className="size-5 text-accent" />
              <div>
                <div className="text-[15px] font-semibold">Connect to a dev engine</div>
                <div className="mt-0.5 text-[12.5px] text-muted">
                  Run <code className="font-mono text-fg">SUTRA_DEV=1 python engine/main.py</code> and paste the port and
                  token it prints.
                </div>
              </div>
            </div>
            <input
              className="h-9 w-full rounded-lg border border-line bg-raised px-3 font-mono text-[12.5px] outline-none focus:border-accent"
              placeholder="Port, e.g. 51234"
              inputMode="numeric"
              value={port}
              onChange={(e) => setPort(e.target.value)}
            />
            <input
              className="h-9 w-full rounded-lg border border-line bg-raised px-3 font-mono text-[12.5px] outline-none focus:border-accent"
              placeholder="Session token"
              type="password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
            />
            <Button variant="primary" type="submit" className="w-full">
              Connect
            </Button>
          </form>
        )}
      </motion.div>
    </div>
  );
}
