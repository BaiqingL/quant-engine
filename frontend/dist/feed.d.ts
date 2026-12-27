import type { PortfolioSummary } from './types.js';
/** The server skips duplicate frames. Verify a quiet feed over HTTP before
 * replacing a stalled socket. Late HTTP results must never undo a newer push. */
export declare class DashboardFeed {
    private readonly render;
    private socket;
    private lastActivity;
    private lastCheck;
    private nextConnect;
    private revision;
    private polling;
    constructor(render: (data: PortfolioSummary, rttMs: number) => void);
    tick(): Promise<void>;
    private disconnect;
    private connect;
}
