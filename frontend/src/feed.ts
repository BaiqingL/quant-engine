import type { PortfolioSummary } from './types.js';
import { setText } from './html.js';

const QUIET_MS = 10_000;
const RECONNECT_MS = 2_000;
const STALLED_MS = 30_000;

function snapshot(data: unknown): PortfolioSummary {
  if (!data || typeof data !== 'object' || !('balances' in data) ||
      !data.balances || typeof data.balances !== 'object' || Array.isArray(data.balances)) {
    throw new Error('Missing portfolio balances');
  }
  return data as PortfolioSummary;
}

/** The server skips duplicate frames. Verify a quiet feed over HTTP before
 * replacing a stalled socket. Late HTTP results must never undo a newer push. */
export class DashboardFeed {
  private socket: WebSocket | null = null;
  private lastActivity = 0;
  private lastCheck = 0;
  private nextConnect = 0;
  private revision = 0;
  private polling = false;

  constructor(private readonly render: (data: PortfolioSummary, rttMs: number) => void) {}

  async tick(): Promise<void> {
    if (!window.location?.host) return;
    const now = Date.now();
    if (this.socket) {
      const age = now - this.lastActivity;
      if (age >= STALLED_MS || (this.socket.readyState !== 1 && age >= QUIET_MS)) {
        this.disconnect(this.socket);
      } else if (this.socket.readyState === 1 && (age < QUIET_MS || now - this.lastCheck < QUIET_MS)) {
        return;
      }
    }
    if (!this.socket && now >= this.nextConnect) this.connect(now);
    if (this.polling || typeof fetch === 'undefined') return;
    this.polling = true;
    this.lastCheck = now;
    const started = performance.now();
    const revision = this.revision;
    try {
      const res = await fetch('/api/v5/status', {
        credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(8000),
      });
      if (res.status === 401) return window.location.reload();
      if (!res.ok) throw new Error();
      const data: unknown = await res.json();
      if (revision === this.revision) {
        this.render(snapshot(data), Math.max(0.1, performance.now() - started));
        setText('ws-status', this.socket?.readyState === 1 ? 'HTTP verified · stream quiet' : 'HTTP fallback');
      }
    } catch {
      if (revision === this.revision) {
        setText('hft-refresh-status', 'Refresh failed — showing last snapshot');
        setText('ws-status', 'Feed unavailable');
      }
    } finally {
      this.polling = false;
    }
  }

  private disconnect(socket: WebSocket): void {
    if (this.socket !== socket) return;
    this.socket = null;
    this.nextConnect = Date.now() + RECONNECT_MS;
    if (socket.readyState < 2) socket.close();
    setText('ws-status', 'HTTP fallback · reconnecting');
  }

  private connect(now: number): void {
    if (typeof WebSocket === 'undefined') return;
    const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const started = performance.now();
    try {
      this.socket = new WebSocket(`${scheme}//${window.location.host}/ws`);
    } catch {
      this.nextConnect = now + RECONNECT_MS;
      return;
    }
    const socket = this.socket;
    this.lastActivity = now;
    let handshakeMs = 0;
    socket.onopen = () => {
      if (this.socket === socket) handshakeMs = Math.max(0.1, performance.now() - started);
    };
    socket.onmessage = (event: MessageEvent<string>) => {
      if (this.socket !== socket) return;
      try {
        this.render(snapshot(JSON.parse(event.data)), handshakeMs);
        this.lastActivity = Date.now();
        ++this.revision;
        setText('ws-status', 'WebSocket connected');
      } catch {
        setText('hft-refresh-status', 'Snapshot unavailable — showing last snapshot');
        this.disconnect(socket);
      }
    };
    socket.onerror = socket.onclose = () => this.disconnect(socket);
  }
}
