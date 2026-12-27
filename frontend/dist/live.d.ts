import type { LiveExecution } from './types.js';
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
    loss: string;
    sync: string;
    note: string;
};
interface HaltReport {
    kill_switch_active: boolean;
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
