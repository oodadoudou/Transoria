/** One load at a time, then a pause: a slow machine must never queue reloads faster than it can apply them. */
export function reloadGate(load: () => Promise<void> | void, pauseMs: number) {
  let run = 0;
  let loading = false;
  let wanted = false;
  let urgent = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const start = async () => {
    const current = ++run;
    clearTimeout(timer);
    timer = undefined;
    loading = true;
    wanted = urgent = false;
    try {
      await load();
    } finally {
      if (current === run) {
        loading = false;
        if (urgent) void start();
        else timer = setTimeout(() => {
          timer = undefined;
          if (wanted) void start();
        }, pauseMs);
      }
    }
  };

  return {
    request(now = false) {
      if (loading || (timer !== undefined && !now)) {
        wanted = true;
        urgent ||= now;
      } else void start();
    },
    cancel() {
      run++;
      clearTimeout(timer);
      timer = undefined;
      loading = wanted = urgent = false;
    },
  };
}
