/**
 * The WebSocket to the director, with reconnecting.
 *
 * The page works without the director: when the socket closes this module keeps trying, with
 * pauses that grow from half a second to five seconds, and tells the page about every change.
 */

/** The pauses between two attempts to connect, in milliseconds. The last one repeats. */
export const RETRY_PAUSES_MS = [500, 1000, 2000, 4000, 5000];

/** The pause before attempt number `attempt` (0 for the first retry). Never more than five seconds. */
export function retryPause(attempt) {
  const index = Math.min(Math.max(0, Math.floor(attempt) || 0), RETRY_PAUSES_MS.length - 1);
  return RETRY_PAUSES_MS[index];
}

/** The address of the director's WebSocket for a page served from `location`. */
export function socketUrl(location) {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${location.host}/ws`;
}

/**
 * Open the connection and keep it open.
 *
 * `handlers.onopen()` is called when a socket opens, `handlers.onmessage(object)` for every JSON
 * object received, and `handlers.onclose()` when the socket is lost. Returns an object with
 * `send(object)` (true when the message went out, false when there is no connection), `connected()`,
 * `healthy()` (call it once the director's hello was accepted, so the pauses start small again),
 * `drop()` (close this socket and try again later, for a director the page cannot work with) and `stop()`.
 */
export function connect(url, handlers) {
  let socket = null;
  let attempt = 0;
  let timer = null;
  let stopped = false;

  function open() {
    timer = null;
    if (stopped) return;
    let ws;
    try {
      ws = new WebSocket(url);
    } catch (error) {
      schedule();
      return;
    }
    socket = ws;
    ws.onopen = () => {
      if (socket !== ws) return;
      handlers.onopen?.();
    };
    ws.onmessage = (event) => {
      if (socket !== ws || typeof event.data !== "string") return;
      let message;
      try {
        message = JSON.parse(event.data);
      } catch (error) {
        console.warn("The director sent a message that is not JSON. It was ignored.");
        return;
      }
      if (message === null || typeof message !== "object" || Array.isArray(message)) return;
      handlers.onmessage?.(message);
    };
    ws.onclose = () => {
      if (socket !== ws) return;
      socket = null;
      handlers.onclose?.();
      schedule();
    };
    // An error is always followed by a close event, which does the work.
    ws.onerror = () => {};
  }

  function schedule() {
    if (stopped || timer !== null) return;
    timer = setTimeout(open, retryPause(attempt));
    attempt += 1;
  }

  open();

  return {
    send(message) {
      if (socket === null || socket.readyState !== WebSocket.OPEN) return false;
      try {
        socket.send(JSON.stringify(message));
        return true;
      } catch (error) {
        return false;
      }
    },
    connected() {
      return socket !== null && socket.readyState === WebSocket.OPEN;
    },
    healthy() {
      attempt = 0;
    },
    drop() {
      const ws = socket;
      if (ws === null) return;
      // Start at the longest pause: a director with the wrong version will not change within half a second.
      attempt = RETRY_PAUSES_MS.length - 1;
      socket = null;
      try {
        ws.close();
      } catch (error) {
        // Closing a socket that is already closing is harmless.
      }
      handlers.onclose?.();
      schedule();
    },
    stop() {
      stopped = true;
      if (timer !== null) clearTimeout(timer);
      timer = null;
      const ws = socket;
      socket = null;
      if (ws !== null) {
        try {
          ws.close();
        } catch (error) {
          // Nothing to do: the page is going away.
        }
      }
    },
  };
}
