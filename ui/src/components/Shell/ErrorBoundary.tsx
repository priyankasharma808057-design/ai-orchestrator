import { Component, type ErrorInfo, type ReactNode } from "react";

type Props = { children: ReactNode };
type State = { error: Error | null; stack: string };

/**
 * Catches a crash anywhere in the app and shows it on a dark card, so a missing model, voice
 * file or engine never leaves a blank or see-through window. "Try again" re-renders the app;
 * "Reload" starts the window fresh.
 */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, stack: "" };

  static getDerivedStateFromError(error: unknown): Partial<State> {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("Sutra UI crashed:", error, info.componentStack);
    this.setState({ stack: (info.componentStack ?? "").trim().split("\n").slice(0, 6).join("\n") });
  }

  render() {
    const { error, stack } = this.state;
    if (!error) return this.props.children;
    return (
      <div className="flex h-full min-h-[160px] items-center justify-center bg-[#0b0f17] p-4 text-[#e6e9ef]" role="alert" data-testid="error-boundary">
        <div className="w-full max-w-[560px] rounded-2xl border border-white/[0.08] bg-[#121722] p-5 shadow-[0_24px_60px_rgb(0_0_0/0.55)] overflow-hidden">
          <div className="text-[15px] font-semibold">Something in this window stopped working</div>
          <p className="mt-1.5 text-[12.5px] leading-relaxed text-[#9aa3b5]">
            The rest of Sutra keeps running. This often happens when a local model or voice file has not been
            downloaded yet; Settings and Setup can fetch them.
          </p>
          <pre className="mt-3 max-h-48 overflow-auto rounded-lg bg-black/40 p-3 font-mono text-[11.5px] whitespace-pre-wrap text-[#f0b4b4] select-text">
            {error.message || error.name}
            {stack ? `\n\n${stack}` : ""}
          </pre>
          <div className="mt-4 flex gap-2">
            <button
              type="button"
              onClick={() => this.setState({ error: null, stack: "" })}
              className="h-8 rounded-lg bg-white/10 px-3 text-[12.5px] font-medium hover:bg-white/15"
            >
              Try again
            </button>
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="h-8 rounded-lg px-3 text-[12.5px] text-[#9aa3b5] hover:bg-white/5 hover:text-[#e6e9ef]"
            >
              Reload
            </button>
          </div>
        </div>
      </div>
    );
  }
}
