import copy
import json
from pathlib import Path
import unittest

from research.whale_flow.parser import (
    PARSER_VERSION, PUMP_PROGRAM, RAYDIUM_PROGRAM, TOKEN_PROGRAM, WSOL_MINT,
    ParseError, parse_transaction,
)

POOL = "PoolAddress"
TOKEN = "TokenMint"
ACTOR = "SwapSigner"
TOKEN_VAULT = "TokenVault"
QUOTE_VAULT = "QuoteVault"
USER_TOKEN = "UserToken"


def b58encode(raw):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = int.from_bytes(raw, "big")
    text = ""
    while n:
        n, digit = divmod(n, 58)
        text = alphabet[digit] + text
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + text


def fixture(program=PUMP_PROGRAM, direction="buy", instruction=None):
    """Hand-built transfer reconciliation fixture; never described as a live fill."""
    if program == PUMP_PROGRAM:
        discriminator = bytes([102, 6, 61, 18, 1, 218, 235, 234] if direction == "buy"
                              else [51, 230, 133, 164, 1, 127, 131, 173])
        accounts = [POOL, ACTOR, "GlobalConfig", TOKEN, WSOL_MINT, USER_TOKEN, "UserQuote",
                    TOKEN_VAULT, QUOTE_VAULT, "ProtocolRecipient", "ProtocolAccount",
                    TOKEN_PROGRAM, TOKEN_PROGRAM, "System", "ATAProgram", "EventAuthority",
                    PUMP_PROGRAM, "CreatorVault", "CreatorAuthority"]
        accounts += (["GlobalVolume", "UserVolume", "FeeConfig", "FeeProgram"] if direction == "buy"
                     else ["FeeConfig", "FeeProgram"])
    else:
        discriminator = bytes([143, 190, 90, 218, 196, 30, 51, 222])
        accounts = [ACTOR, "PoolAuthority", "AMMConfig", POOL]
        accounts += (["UserQuote", USER_TOKEN, QUOTE_VAULT, TOKEN_VAULT] if direction == "buy"
                     else [USER_TOKEN, "UserQuote", TOKEN_VAULT, QUOTE_VAULT])
        accounts += [TOKEN_PROGRAM, TOKEN_PROGRAM]
        accounts += [WSOL_MINT, TOKEN] if direction == "buy" else [TOKEN, WSOL_MINT]
        accounts += ["Observation"]
    if instruction == "pump_buy_exact_quote_in":
        discriminator = bytes([198, 46, 21, 82, 180, 217, 232, 112])
    if instruction == "raydium_swap_base_output":
        discriminator = bytes([55, 217, 98, 86, 163, 74, 180, 173])
    keys = list(dict.fromkeys([ACTOR, "FeePayer", *accounts, program]))
    def balance(account, mint, raw, owner, decimals):
        return {"accountIndex": keys.index(account), "mint": mint, "owner": owner,
                "programId": TOKEN_PROGRAM,
                "uiTokenAmount": {"amount": str(raw), "decimals": decimals,
                                  "uiAmount": None, "uiAmountString": "ignored"}}
    def transfer(source, destination, raw):
        return {"programId": TOKEN_PROGRAM, "stackHeight": 2,
                "parsed": {"type": "transfer", "info": {
                    "source": source, "destination": destination, "amount": str(raw)}}}
    signed = 1 if direction == "buy" else -1
    token_raw, quote_raw = 1_000_000_000, 10_000_000_000
    token_source, token_dest = ((TOKEN_VAULT, USER_TOKEN) if direction == "buy"
                                else (USER_TOKEN, TOKEN_VAULT))
    quote_source, quote_dest = (("UserQuote", QUOTE_VAULT) if direction == "buy"
                                else (QUOTE_VAULT, "UserQuote"))
    return {
        "slot": 470_000_001, "blockTime": 1794290000, "version": 0,
        "transaction": {"signatures": ["PublicTransactionSignature"], "message": {
            "accountKeys": [{"pubkey": key, "signer": key in (ACTOR, "FeePayer"),
                             "writable": True} for key in keys],
            "instructions": [{"programId": program, "accounts": accounts,
                              "data": b58encode(discriminator + b"\x01" * 16)}]}},
        "meta": {"err": None, "fee": 5000,
                 "preTokenBalances": [balance(TOKEN_VAULT, TOKEN, 1_000_000_000_000, "PoolAuthority", 6),
                                      balance(QUOTE_VAULT, WSOL_MINT, 1_000_000_000_000, "PoolAuthority", 9),
                                      balance(USER_TOKEN, TOKEN, token_raw if direction == "sell" else 0, ACTOR, 6)],
                 "postTokenBalances": [balance(TOKEN_VAULT, TOKEN, 1_000_000_000_000 - signed * token_raw, "PoolAuthority", 6),
                                       balance(QUOTE_VAULT, WSOL_MINT, 1_000_000_000_000 + signed * quote_raw, "PoolAuthority", 9),
                                       balance(USER_TOKEN, TOKEN, token_raw if direction == "buy" else 0, ACTOR, 6)],
                 # UserQuote deliberately has no pre/post entry: wrapping and
                 # closing transient WSOL accounts must not require SOL guesses.
                 "innerInstructions": [{"index": 0, "instructions": [
                     transfer(quote_source, quote_dest, quote_raw),
                     transfer(token_source, token_dest, token_raw)]}]},
    }


def parse(tx):
    return parse_transaction(tx, pool_address=POOL, token_address=TOKEN)


class ParserTests(unittest.TestCase):
    def rejected(self, tx, reason):
        with self.assertRaises(ParseError) as raised:
            parse(tx)
        self.assertEqual(raised.exception.reason, reason)

    def test_pump_buy_and_sell_and_wrapped_sol(self):
        for direction in ("buy", "sell"):
            with self.subTest(direction=direction):
                event = parse(fixture(direction=direction))
                self.assertEqual(event["direction"], direction)
                self.assertEqual(event["trader"], ACTOR)
                self.assertEqual(event["token_amount_raw"], "1000000000")
                self.assertEqual(event["token_amount"], 1000)
                self.assertEqual(event["pool_quote_amount"], 10)
                self.assertEqual(event["parser_version"], PARSER_VERSION)

    def test_all_five_supported_swap_discriminators(self):
        for program, direction, instruction in [
                (PUMP_PROGRAM, "buy", "pump_buy_exact_quote_in"),
                (RAYDIUM_PROGRAM, "buy", None),
                (RAYDIUM_PROGRAM, "sell", None),
                (RAYDIUM_PROGRAM, "buy", "raydium_swap_base_output")]:
            with self.subTest(program=program, direction=direction, instruction=instruction):
                self.assertEqual(parse(fixture(program, direction, instruction))["direction"], direction)

    def test_new_user_token_account_and_missing_user_owner(self):
        tx = fixture()
        tx["meta"]["preTokenBalances"].pop()
        self.assertEqual(parse(tx)["trader"], ACTOR)
        tx["meta"]["postTokenBalances"][-1].pop("owner")
        self.assertIsNone(parse(tx)["trader"])

    def test_fee_payer_is_not_inferred_to_be_trader(self):
        tx = fixture()
        for key in tx["transaction"]["message"]["accountKeys"]:
            key["signer"] = key["pubkey"] == "FeePayer"
        self.assertIsNone(parse(tx)["trader"])

    def test_routed_output_is_not_wallet_accumulation(self):
        tx = fixture()
        tx["meta"]["postTokenBalances"][-1]["uiTokenAmount"]["amount"] = "0"
        event = parse(tx)
        self.assertEqual(event["direction"], "buy")
        self.assertIsNone(event["trader"])
        self.assertFalse(event["trader_token_net_flow_verified"])
        self.assertEqual(event["user_token_balance_delta_raw"], "0")
        tx = fixture()
        for phase in ("preTokenBalances", "postTokenBalances"):
            tx["meta"][phase][-1]["owner"] = "FeePayer"
        self.assertIsNone(parse(tx)["trader"])

    def test_failed_transaction(self):
        tx = fixture(); tx["meta"]["err"] = {"InstructionError": [0, "Custom"]}
        self.rejected(tx, "failed_or_unknown_transaction_status")

    def test_non_swap_pool_write(self):
        tx = fixture(); tx["transaction"]["message"]["instructions"][0]["data"] = b58encode(b"deposit!" + b"\0" * 16)
        self.rejected(tx, "no_supported_swap")

    def test_multiple_swaps_and_wrong_pool(self):
        tx = fixture()
        tx["transaction"]["message"]["instructions"].append(copy.deepcopy(tx["transaction"]["message"]["instructions"][0]))
        self.rejected(tx, "multiple_swaps_ambiguous")
        tx = fixture(); tx["transaction"]["message"]["instructions"][0]["accounts"][0] = "GlobalConfig"
        self.rejected(tx, "pool_identity_mismatch")

    def test_missing_vault_is_not_treated_as_zero(self):
        tx = fixture(); tx["meta"]["preTokenBalances"].pop(0)
        self.rejected(tx, "missing_vault_balance")

    def test_transfer_fee_or_unexplained_vault_change_rejected(self):
        tx = fixture(); tx["meta"]["postTokenBalances"][0]["uiTokenAmount"]["amount"] = "999000000001"
        self.rejected(tx, "vault_transfers_do_not_reconcile")

    def test_unrelated_transfer_cannot_contaminate_size(self):
        tx = fixture()
        tx["transaction"]["message"]["instructions"].append(copy.deepcopy(tx["meta"]["innerInstructions"][0]["instructions"][0]))
        self.rejected(tx, "vault_transfer_outside_swap")

    def test_mint_and_decimals_identity(self):
        tx = fixture(); tx["meta"]["postTokenBalances"][0]["mint"] = WSOL_MINT
        self.rejected(tx, "vault_mint_or_decimals_mismatch")
        tx = fixture(); tx["meta"]["postTokenBalances"][1]["uiTokenAmount"]["decimals"] = 6
        self.rejected(tx, "vault_mint_or_decimals_mismatch")

    def test_nested_swap_requires_stack_membership(self):
        tx = fixture()
        message = tx["transaction"]["message"]
        swap = message["instructions"][0]
        swap["stackHeight"] = 2
        message["accountKeys"].append({"pubkey": "Router", "signer": False})
        message["instructions"] = [{"programId": "Router", "accounts": [], "data": ""}]
        transfers = tx["meta"]["innerInstructions"][0]["instructions"]
        for transfer in transfers:
            transfer["stackHeight"] = 3
        tx["meta"]["innerInstructions"][0]["instructions"] = [swap, *transfers]
        self.assertEqual(parse(tx)["trader"], ACTOR)
        transfers[0]["stackHeight"] = 2
        self.rejected(tx, "vault_transfer_outside_swap")

    def test_raw_v0_loaded_addresses_and_parsed_expansion(self):
        tx = fixture(RAYDIUM_PROGRAM)
        message = tx["transaction"]["message"]
        keys = [row["pubkey"] for row in message["accountKeys"]]
        message["accountKeys"] = keys[:-5]
        message["header"] = {"numRequiredSignatures": 1}
        tx["meta"]["loadedAddresses"] = {"writable": keys[-5:], "readonly": []}
        swap = message["instructions"][0]
        swap["programIdIndex"] = keys.index(swap.pop("programId"))
        swap["accounts"] = [keys.index(value) for value in swap["accounts"]]
        self.assertEqual(parse(tx)["pool_quote_amount_raw"], "10000000000")
        tx = fixture()
        # Providers may emit loadedAddresses even though jsonParsed keys were
        # already expanded. They must not be appended a second time.
        tx["meta"]["loadedAddresses"] = {"writable": ["TokenVault"], "readonly": []}
        self.assertEqual(parse(tx)["pool_quote_amount"], 10)

    def test_invalid_amount_and_duplicate_index(self):
        tx = fixture(); tx["meta"]["preTokenBalances"][0]["uiTokenAmount"]["amount"] = 1.2
        self.rejected(tx, "invalid_token_amount")
        tx = fixture(); tx["meta"]["preTokenBalances"].append(copy.deepcopy(tx["meta"]["preTokenBalances"][0]))
        self.rejected(tx, "duplicate_token_balance")

    def test_malformed_payloads_have_stable_reason(self):
        for value in (None, [], {}, {"meta": {"err": None}, "transaction": {"message": []}}):
            with self.subTest(value=value), self.assertRaises(ParseError):
                parse(value)

    def test_public_mainnet_fixture(self):
        paths = list((Path(__file__).parent / "fixtures").glob("*_mainnet.json"))
        if not paths:
            self.skipTest("RPC transaction endpoint unavailable during fixture capture")
        for path in paths:
            fixture_data = json.loads(path.read_text())
            provenance = fixture_data["provenance"]
            event = parse_transaction(fixture_data["transaction"],
                                      pool_address=provenance["pool_address"],
                                      token_address=provenance["token_address"])
            self.assertEqual(event["signature"], provenance["signature"])
            self.assertEqual(event["slot"], provenance["slot"])
            self.assertGreater(event["pool_quote_amount"], 0)


if __name__ == "__main__":
    unittest.main()
