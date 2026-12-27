import type { HlCoinTelemetry } from './types.js';
export declare function legValues(coin?: HlCoinTelemetry): {
    label: "Wick supply" | "Funding impulse" | "Efficiency" | "Funding spread" | "Body chop" | "Premium gap" | "Participation" | "Funding flips" | "Vol of vol" | "CLV acceleration" | "Tail ratio" | "Return AC(1)" | "Trade AC(1)" | "Premium impulse";
    key: "v1013_c18n_o1" | "v1013_fb1c_o1" | "v1013_kf48p_o1" | "v1013_f_disp_o1" | "v1013_brcp_o1" | "v1014_fp_ret_div_o1" | "v1014_part18_o1" | "v1014_f_flip72_o1" | "v1014_vov72_o1" | "v1015_clv_acc12_48_o1" | "v1015_n_tail18_72_o1" | "v1015_r_ac1_24_72_o1" | "v1015_n_nt_ac1_72_o1" | "v1015_n_p_imp12_72_o1";
    value: string;
    number: number;
}[];
export declare function renderLegs(coins: HlCoinTelemetry[]): void;
