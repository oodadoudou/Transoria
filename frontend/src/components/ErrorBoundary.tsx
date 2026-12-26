import { Component, type ErrorInfo, type ReactNode } from "react";

import { useMessages } from "@/locales";
import { Button } from "./Button";
import styles from "./ErrorBoundary.module.css";

interface Props {
  /** A new value drops the error: the place that failed is no longer shown. */
  resetKey?: string;
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/** Keeps a failure inside the page it happened in; without one React removes the whole app. */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };
  private retriedKey: string | undefined | null = null;

  static getDerivedStateFromError(error: unknown): State {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error(error, info.componentStack);
    // Leaving a page can fail after the next one is already up, so try that one before giving up.
    if (this.retriedKey === this.props.resetKey) return;
    this.retriedKey = this.props.resetKey;
    this.setState({ error: null });
  }

  componentDidUpdate(previous: Props) {
    if (previous.resetKey === this.props.resetKey) return;
    this.retriedKey = null;
    if (this.state.error) this.setState({ error: null });
  }

  render() {
    return this.state.error ? <Failed error={this.state.error} /> : this.props.children;
  }
}

function Failed({ error }: { error: Error }) {
  const text = useMessages().pageError;
  return (
    <div className={styles.failed} role="alert">
      <h1>{text.title}</h1>
      <code>{error.message}</code>
      <Button onClick={() => window.location.reload()}>{text.reload}</Button>
    </div>
  );
}
