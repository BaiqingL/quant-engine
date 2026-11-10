"""Conservative attribution of *completed* PumpSwap/Raydium CPMM swaps.

This module does not submit transactions or infer pending orders. The RPC result
must come from getTransaction at confirmed/finalized commitment. Account balances
and parsed SPL transfers are reconciled, rather than interpreting native SOL
balance changes (which also contain rent, tips, and transaction fees).

Pinned instruction schemas:
https://github.com/pump-fun/pump-public-docs/blob/8cda1fa30ea658b20909d8aedf002047119388d2/idl/pump_amm.json
https://github.com/raydium-io/raydium-cp-swap/blob/b3187ae53a1b95a201f855a59024a12ca8f5b51a/programs/cp-swap/src/instructions/swap_base_input.rs
https://github.com/raydium-io/raydium-cp-swap/blob/b3187ae53a1b95a201f855a59024a12ca8f5b51a/programs/cp-swap/src/instructions/swap_base_output.rs

Amounts describe net pool-vault flow, NOT the trader's all-in spend/receipts.
Token-2022 transfer-fee flows that do not reconcile are deliberately rejected.
"""

from decimal import Decimal
import math

PARSER_VERSION = "completed_swap_v1"
PUMP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
RAYDIUM_PROGRAM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
WSOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
_TOKEN_PROGRAMS = {TOKEN_PROGRAM, TOKEN_2022_PROGRAM}
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_SWAPS = {
    (PUMP_PROGRAM, bytes([102, 6, 61, 18, 1, 218, 235, 234])): "pump_buy",
    (PUMP_PROGRAM, bytes([198, 46, 21, 82, 180, 217, 232, 112])): "pump_buy_exact_quote_in",
    (PUMP_PROGRAM, bytes([51, 230, 133, 164, 1, 127, 131, 173])): "pump_sell",
    (RAYDIUM_PROGRAM, bytes([143, 190, 90, 218, 196, 30, 51, 222])): "raydium_swap_base_input",
    (RAYDIUM_PROGRAM, bytes([55, 217, 98, 86, 163, 74, 180, 173])): "raydium_swap_base_output",
}


class ParseError(ValueError):
    """A stable reason code; do not include raw RPC payloads or credentials."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _uint(value, reason, limit=2**64 - 1):
    if isinstance(value, str):
        if not value or not value.isascii() or not value.isdigit():
            raise ParseError(reason)
        value = int(value)
    if type(value) is not int or not 0 <= value <= limit:
        raise ParseError(reason)
    return value


def _b58decode(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise ParseError("invalid_instruction_data")
    number = 0
    for char in value:
        digit = _BASE58.find(char)
        if digit < 0:
            raise ParseError("invalid_instruction_data")
        number = number * 58 + digit
    size = (number.bit_length() + 7) // 8
    return b"\0" * (len(value) - len(value.lstrip("1"))) + number.to_bytes(size, "big")


def _keys(message, meta):
    rows = message.get("accountKeys")
    if not isinstance(rows, list) or not rows:
        raise ParseError("missing_account_keys")
    keys, signers = [], set()
    parsed = isinstance(rows[0], dict)
    if parsed:
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("pubkey"), str):
                raise ParseError("invalid_account_keys")
            keys.append(row["pubkey"])
            if row.get("signer") is True:
                signers.add(row["pubkey"])
        # jsonParsed already expands address lookup tables; appending them would
        # silently corrupt pre/postTokenBalances accountIndex resolution.
    else:
        if not all(isinstance(key, str) for key in rows):
            raise ParseError("invalid_account_keys")
        keys.extend(rows)
        required = _uint(message.get("header", {}).get("numRequiredSignatures"),
                         "missing_signer_header", len(rows))
        signers.update(rows[:required])
        loaded = meta.get("loadedAddresses") or {}
        for name in ("writable", "readonly"):
            values = loaded.get(name, [])
            if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
                raise ParseError("invalid_loaded_addresses")
            keys.extend(values)
    if len(set(keys)) != len(keys):
        raise ParseError("duplicate_account_keys")
    return keys, signers


def _address(value, keys):
    if type(value) is int and 0 <= value < len(keys):
        return keys[value]
    if isinstance(value, str) and value in keys:
        return value
    raise ParseError("invalid_instruction_account")


def _instructions(message, meta, keys):
    outer = message.get("instructions")
    if not isinstance(outer, list):
        raise ParseError("missing_instructions")
    inner = {}
    groups = meta.get("innerInstructions")
    if groups is None:
        raise ParseError("missing_inner_instructions")
    if not isinstance(groups, list):
        raise ParseError("invalid_inner_instructions")
    for group in groups:
        if not isinstance(group, dict):
            raise ParseError("invalid_inner_instructions")
        index = _uint(group.get("index"), "invalid_inner_index", len(outer) - 1)
        if index in inner or not isinstance(group.get("instructions"), list):
            raise ParseError("invalid_inner_instructions")
        inner[index] = group["instructions"]
    flattened = []
    for index, instruction in enumerate(outer):
        for position, row in [(None, instruction), *enumerate(inner.get(index, []))]:
            if not isinstance(row, dict):
                raise ParseError("invalid_instruction")
            program = row.get("programId")
            if program is None:
                program = _address(row.get("programIdIndex"), keys)
            if not isinstance(program, str) or program not in keys:
                raise ParseError("invalid_program_id")
            raw_accounts = row.get("accounts", [])
            if not isinstance(raw_accounts, list):
                raise ParseError("invalid_instruction_accounts")
            accounts = [_address(value, keys) for value in raw_accounts]
            data = _b58decode(row["data"]) if "data" in row else b""
            flattened.append({"program": program, "accounts": accounts, "data": data,
                              "parsed": row.get("parsed"), "outer": index,
                              "inner": position, "height": row.get("stackHeight")})
    return flattened


def _balances(meta, keys, name):
    rows = meta.get(name)
    if not isinstance(rows, list):
        raise ParseError("missing_token_balances")
    output = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ParseError("invalid_token_balance")
        index = _uint(row.get("accountIndex"), "invalid_balance_index", len(keys) - 1)
        address = keys[index]
        if address in output:
            raise ParseError("duplicate_token_balance")
        ui = row.get("uiTokenAmount")
        if not isinstance(ui, dict) or not isinstance(row.get("mint"), str):
            raise ParseError("invalid_token_balance")
        output[address] = {
            "raw": _uint(ui.get("amount"), "invalid_token_amount"),
            "decimals": _uint(ui.get("decimals"), "invalid_token_decimals", 255),
            "mint": row["mint"], "owner": row.get("owner"),
            "program": row.get("programId"),
        }
    return output


def _vault_delta(address, mint, before, after):
    pre, post = before.get(address), after.get(address)
    if pre is None or post is None:
        # Pool vaults cannot be newly-created/closed within the supported swap.
        # Never silently interpret missing RPC balance data as a zero balance.
        raise ParseError("missing_vault_balance")
    if pre["mint"] != mint or post["mint"] != mint or pre["decimals"] != post["decimals"]:
        raise ParseError("vault_mint_or_decimals_mismatch")
    for row in (pre, post):
        if row["program"] is not None and row["program"] not in _TOKEN_PROGRAMS:
            raise ParseError("unsupported_token_program")
    if pre["owner"] and post["owner"] and pre["owner"] != post["owner"]:
        raise ParseError("vault_owner_changed")
    return post["raw"] - pre["raw"], pre["decimals"]


def _is_child(instruction, swap, instructions):
    if instruction["outer"] != swap["outer"] or instruction["inner"] is None:
        return False
    if swap["inner"] is None:
        return True
    if instruction["inner"] <= swap["inner"]:
        return False
    height = swap["height"]
    if type(height) is not int or height < 2:
        raise ParseError("ambiguous_cpi_stack")
    for item in instructions:
        if item["outer"] != swap["outer"] or item["inner"] is None:
            continue
        if swap["inner"] < item["inner"] <= instruction["inner"]:
            if type(item["height"]) is not int:
                raise ParseError("ambiguous_cpi_stack")
            if item["height"] <= height:
                return False
    return True


def _transfer(instruction):
    """Return SPL transfer endpoints/amount, or an account-touch set to reject."""
    parsed = instruction["parsed"]
    if isinstance(parsed, dict):
        info = parsed.get("info")
        if not isinstance(info, dict):
            raise ParseError("invalid_token_instruction")
        touches = {v for v in info.values() if isinstance(v, str)}
        if parsed.get("type") not in ("transfer", "transferChecked"):
            return None, touches
        amount = info.get("amount")
        if parsed["type"] == "transferChecked":
            amount = (info.get("tokenAmount") or {}).get("amount")
        if not isinstance(info.get("source"), str) or not isinstance(info.get("destination"), str):
            raise ParseError("invalid_token_transfer")
        return (info["source"], info["destination"],
                _uint(amount, "invalid_transfer_amount")), touches
    accounts, data = instruction["accounts"], instruction["data"]
    if data and data[0] == 3 and len(data) == 9 and len(accounts) >= 3:
        return (accounts[0], accounts[1], int.from_bytes(data[1:9], "little")), set(accounts)
    if data and data[0] == 12 and len(data) == 10 and len(accounts) >= 4:
        return (accounts[0], accounts[2], int.from_bytes(data[1:9], "little")), set(accounts)
    return None, set(accounts)


def _decimal_amount(raw, decimals):
    exact = format(Decimal(raw).scaleb(-decimals), "f")
    value = float(exact)
    if not math.isfinite(value) or value <= 0:
        raise ParseError("nonpositive_or_nonfinite_amount")
    return value, exact


def parse_transaction(transaction_result, *, pool_address, token_address):
    """Parse one unambiguous supported swap, or raise ParseError(reason).

    Both jsonParsed and raw json/v0 account indexing are supported. Routing is
    accepted only when one known swap is present and all pool-vault transfers
    belong to that invocation. A trader is reported only when the swap authority
    is a transaction signer AND owns its token-side account; otherwise it is
    explicitly unknown. A fee payer or an AMM program is never called a whale.
    """
    try:
        return _parse_transaction(transaction_result, pool_address, token_address)
    except ParseError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
        raise ParseError("malformed_transaction") from None


def _parse_transaction(result, pool_address, token_address):
    if not isinstance(result, dict):
        raise ParseError("transaction_unavailable")
    meta, transaction = result.get("meta"), result.get("transaction")
    if not isinstance(meta, dict) or not isinstance(transaction, dict):
        raise ParseError("missing_transaction_metadata")
    if "err" not in meta or meta["err"] is not None:
        raise ParseError("failed_or_unknown_transaction_status")
    message = transaction.get("message")
    if not isinstance(message, dict):
        raise ParseError("missing_message")
    signatures = transaction.get("signatures")
    if (not isinstance(signatures, list) or not signatures
            or not isinstance(signatures[0], str) or not signatures[0]):
        raise ParseError("missing_transaction_signature")
    slot = _uint(result.get("slot"), "invalid_slot")
    if slot == 0:
        raise ParseError("invalid_slot")
    block_time = result.get("blockTime")
    if block_time is not None:
        block_time = _uint(block_time, "invalid_block_time", 2**63 - 1)
    keys, signers = _keys(message, meta)
    if pool_address not in keys or token_address not in keys:
        raise ParseError("market_not_in_transaction")
    instructions = _instructions(message, meta, keys)
    swaps = [row for row in instructions if (row["program"], row["data"][:8]) in _SWAPS]
    if not swaps:
        raise ParseError("no_supported_swap")
    if len(swaps) != 1:
        raise ParseError("multiple_swaps_ambiguous")
    swap = swaps[0]
    name = _SWAPS[(swap["program"], swap["data"][:8])]
    accounts = swap["accounts"]
    if len(swap["data"]) < 24:
        raise ParseError("truncated_swap_arguments")
    if swap["program"] == PUMP_PROGRAM:
        minimum = 21 if name == "pump_sell" else 23
        if len(accounts) < minimum:
            raise ParseError("truncated_swap_accounts")
        pool, actor = accounts[0], accounts[1]
        base, quote = accounts[3], accounts[4]
        if base != token_address or quote not in (WSOL_MINT, USDC_MINT):
            raise ParseError("unsupported_pair_orientation")
        token_vault, quote_vault, user_token = accounts[7], accounts[8], accounts[5]
        direction = "sell" if name == "pump_sell" else "buy"
        if accounts[11] not in _TOKEN_PROGRAMS or accounts[12] not in _TOKEN_PROGRAMS:
            raise ParseError("unsupported_token_program")
    else:
        if len(accounts) < 13:
            raise ParseError("truncated_swap_accounts")
        actor, pool = accounts[0], accounts[3]
        mint_in, mint_out = accounts[10], accounts[11]
        if mint_out == token_address and mint_in in (WSOL_MINT, USDC_MINT):
            direction, quote = "buy", mint_in
            token_vault, quote_vault, user_token = accounts[7], accounts[6], accounts[5]
        elif mint_in == token_address and mint_out in (WSOL_MINT, USDC_MINT):
            direction, quote = "sell", mint_out
            token_vault, quote_vault, user_token = accounts[6], accounts[7], accounts[4]
        else:
            raise ParseError("unsupported_pair_orientation")
        if accounts[8] not in _TOKEN_PROGRAMS or accounts[9] not in _TOKEN_PROGRAMS:
            raise ParseError("unsupported_token_program")
    if pool != pool_address:
        raise ParseError("pool_identity_mismatch")
    if len({pool, token_vault, quote_vault, user_token}) != 4:
        raise ParseError("aliased_swap_accounts")
    for row in instructions:
        if row is not swap and row["program"] in (PUMP_PROGRAM, RAYDIUM_PROGRAM) and pool in row["accounts"]:
            raise ParseError("additional_pool_operation")
    before = _balances(meta, keys, "preTokenBalances")
    after = _balances(meta, keys, "postTokenBalances")
    token_delta, token_decimals = _vault_delta(token_vault, token_address, before, after)
    quote_delta, quote_decimals = _vault_delta(quote_vault, quote, before, after)
    if quote_decimals != (9 if quote == WSOL_MINT else 6):
        raise ParseError("quote_decimals_mismatch")
    if (direction == "buy" and not (token_delta < 0 < quote_delta)) or (
            direction == "sell" and not (quote_delta < 0 < token_delta)):
        raise ParseError("vault_direction_mismatch")
    vaults = {token_vault, quote_vault}
    transfer_net = {vault: 0 for vault in vaults}
    token_user_flow = 0
    for row in instructions:
        if row["program"] not in _TOKEN_PROGRAMS:
            continue
        transfer, touches = _transfer(row)
        if not vaults.intersection(touches):
            continue
        if not _is_child(row, swap, instructions):
            raise ParseError("vault_transfer_outside_swap")
        if transfer is None:
            raise ParseError("unsupported_vault_operation")
        source, destination, amount = transfer
        if source == destination or amount == 0:
            raise ParseError("invalid_vault_transfer")
        for vault in vaults:
            transfer_net[vault] += amount * ((destination == vault) - (source == vault))
        if source == token_vault and destination == user_token:
            token_user_flow += amount
        if source == user_token and destination == token_vault:
            token_user_flow -= amount
    if transfer_net[token_vault] != token_delta or transfer_net[quote_vault] != quote_delta:
        raise ParseError("vault_transfers_do_not_reconcile")
    if token_user_flow != -token_delta:
        raise ParseError("token_recipient_ambiguous")
    user_rows = [row for row in (before.get(user_token), after.get(user_token)) if row is not None]
    if any(row["mint"] != token_address or row["decimals"] != token_decimals for row in user_rows):
        raise ParseError("user_token_identity_mismatch")
    owners = {row["owner"] for row in user_rows if row["owner"]}
    if len(owners) > 1:
        raise ParseError("user_token_owner_changed")
    # A router may buy here and immediately spend the output elsewhere. The
    # authority/owner can still be a real signer, but that is not evidence this
    # wallet accumulated the token. Require the net token-account balance change
    # to match this pool's flow before supplying a trader identity to the study.
    pre_user, post_user = before.get(user_token), after.get(user_token)
    user_delta = ((post_user["raw"] if post_user else 0)
                  - (pre_user["raw"] if pre_user else 0)) if user_rows else None
    trader = (actor if actor in signers and owners == {actor}
              and user_delta == -token_delta else None)
    token_amount, token_decimal = _decimal_amount(abs(token_delta), token_decimals)
    quote_amount, quote_decimal = _decimal_amount(abs(quote_delta), quote_decimals)
    return {
        "parser_version": PARSER_VERSION, "signature": signatures[0], "slot": slot,
        "block_time": block_time, "pool_address": pool_address, "token_address": token_address,
        "program_id": swap["program"], "instruction": name,
        "trader": trader, "swap_authority": actor,
        "trader_attribution": "signer_and_token_account_owner" if trader else "unknown",
        "trader_token_net_flow_verified": trader is not None,
        "user_token_balance_delta_raw": str(user_delta) if user_delta is not None else None,
        "direction": direction, "token_amount": token_amount,
        "token_amount_raw": str(abs(token_delta)), "token_amount_decimal": token_decimal,
        "token_decimals": token_decimals, "pool_quote_amount": quote_amount,
        "pool_quote_amount_raw": str(abs(quote_delta)), "pool_quote_amount_decimal": quote_decimal,
        "quote_mint": quote, "quote_decimals": quote_decimals,
        "token_vault": token_vault, "quote_vault": quote_vault,
        "amount_basis": "reconciled_pool_vault_flow_not_trader_all_in_spend",
    }
