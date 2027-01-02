import type { EquityPoint, LiveExecution } from './types.js';
export declare function currentBalance(t?: LiveExecution | null, now?: number): EquityPoint['exchange'];
/** Only actual account observations belong on a LIVE curve. A transfer
 * changes this series without necessarily changing the strategy's PnL. */
export declare function balanceSeries(history: EquityPoint[], latest: EquityPoint['exchange'], base: number): EquityPoint[];
export declare function readiness(t: LiveExecution, now?: number): {
    state: string;
    mode: "LIVE" | "PAPER";
    halted: boolean;
    network: string;
    account: string;
    agent: string;
    balances: string;
    wallet: string;
    breaker: string;
    levels: string;
    depth: string;
    entries: {
        title: string;
        time: string;
        details: string;
    }[];
    loss: string;
    sync: string;
    note: string;
};
interface HaltReport {
    kill_switch_active: boolean;
    reason?: string;
    halt_persisted?: boolean;
    wallet_configured?: boolean;
    exchange_clear?: boolean;
    remaining_orders?: number | null;
    remaining_positions?: number | null;
}
export declare function haltFeedback(report: HaltReport): string;
export declare function requestHalt(confirmed: boolean, send?: typeof fetch, acknowledge?: (report: HaltReport) => void): Promise<boolean>;
export declare function showExecution(data: LiveExecution | null): void;
export declare function bindExecution(): void;
export {};
