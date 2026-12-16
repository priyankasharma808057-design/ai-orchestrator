import "@fontsource-variable/inter";
import "@fontsource-variable/jetbrains-mono";
import "./index.css";

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import App from "./App";
import { ErrorBoundary } from "./components/Shell/ErrorBoundary";
import { windowKind } from "./lib/desktop";

// Companion windows are transparent; only the main window paints the app background.
if (windowKind() !== "main") document.documentElement.classList.add("overlay-window");

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
