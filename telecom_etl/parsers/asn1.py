"""ASN.1 BER parser for telecom CDR files.

Supports:
- GGSN CDRs (3GPP TS 32.298)
- SGSN CDRs (3GPP TS 32.298)
- MSC CDRs (3GPP TS 32.298)
- TAP3 files (GSM TD.57)

Uses pycrate compiled 3GPP schemas for PGW/GGSN (tag 79) decoding,
with hand-coded BER fallback for Huawei MSC and SGSN (tag 21) formats.
No external schema files required - auto-detects CDR type from filename.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterator, Optional

from telecom_etl.exceptions import InvalidFormatError, ParserError
from telecom_etl.models import FileMetadata
from telecom_etl.parsers.base import BaseParser, ParserResult
from telecom_etl.utils import sanitize_identifier, extract_flow_token

logger = logging.getLogger(__name__)

# Lazy-loaded pycrate schema objects
_GPRSRecord = None
_TAP3BatchControlInfo = None
_load_lock = __import__("threading").Lock()
_preload_thread = None


def _do_load_gprs():
    """Import pycrate CDR module (suppressing noisy OID warnings).

    Pycrate's init_modules() prints OID conflict warnings via print().
    We monkey-patch builtins.print during import to suppress them.
    This is thread-safe unlike sys.stdout/stderr redirection.
    """
    import builtins

    original_print = builtins.print
    builtins.print = lambda *a, **kw: None
    try:
        from pycrate_asn1dir.CDR import GPRSChargingDataTypes
        return GPRSChargingDataTypes.GPRSRecord
    finally:
        builtins.print = original_print


def preload_pycrate():
    """Start loading pycrate in a background thread.

    Call this early (e.g., at CLI startup) so the ~1s import
    happens while other setup work proceeds in parallel.
    """
    global _preload_thread
    if _GPRSRecord is not None or _preload_thread is not None:
        return

    import threading

    def _bg_load():
        global _GPRSRecord
        try:
            _GPRSRecord = _do_load_gprs()
        except Exception:
            pass

    _preload_thread = threading.Thread(target=_bg_load, daemon=True)
    _preload_thread.start()


def _load_gprs_record():
    """Get pycrate GPRSRecord, waiting for background preload if needed."""
    global _GPRSRecord, _preload_thread
    if _GPRSRecord is not None:
        return _GPRSRecord
    with _load_lock:
        if _GPRSRecord is not None:
            return _GPRSRecord
        # If preload thread is running, wait for it
        if _preload_thread is not None:
            _preload_thread.join(timeout=10)
            if _GPRSRecord is not None:
                return _GPRSRecord
        # Fallback: load synchronously
        _GPRSRecord = _do_load_gprs()
    return _GPRSRecord


# CDR type mappings
CDR_TYPES = {
    "ggsn": "GGSN/PGW Records",
    "sgw": "SGW Records",
    "sgsn": "SGSN Records",
    "msc": "MSC Call Records",
    "tap": "TAP3 Roaming Records",
    "sms": "SMS Records",
    "cdr": "Generic CDR",
}


class ASN1Parser(BaseParser):
    """Parser for ASN.1 BER encoded CDR files.

    Handles multiple CDR types without requiring schema files:
    - GGSN/SGSN (GPRS data records)
    - MSC (voice/SMS records)
    - TAP3 (roaming records)

    Auto-detects CDR type from filename patterns.
    """

    def __init__(
        self,
        cdr_type: str = "auto",
        flatten_nested: bool = True,
        include_raw: bool = False,
    ):
        """Initialize ASN.1 parser.

        Args:
            cdr_type: CDR type hint ('ggsn', 'sgsn', 'msc', 'tap', 'auto').
            flatten_nested: Flatten nested structures to underscore notation.
            include_raw: Include raw hex bytes in output.
        """
        self._cdr_type = cdr_type.lower()
        self._flatten_nested = flatten_nested
        self._include_raw = include_raw
        self._pycrate_available = None

    @property
    def name(self) -> str:
        return "ASN.1 BER Parser"

    @property
    def supported_extensions(self) -> tuple[str, ...]:
        return (".ber", ".asn", ".asn1", ".cdr", ".dat", ".bin")

    def _check_pycrate(self) -> bool:
        """Check if pycrate is available."""
        if self._pycrate_available is None:
            try:
                import pycrate_core
                self._pycrate_available = True
            except ImportError:
                self._pycrate_available = False
        return self._pycrate_available

    def can_parse(self, file_path: Path) -> bool:
        """Check if file can be parsed as ASN.1 BER."""
        if file_path.suffix.lower() in self.supported_extensions:
            return True

        # Try to detect BER format by reading first bytes
        try:
            with open(file_path, "rb") as f:
                header = f.read(8)
                # BER typically starts with tag byte
                if header and (header[0] == 0x30 or 0xA0 <= header[0] <= 0xBF):
                    return True
                # Huawei length-prefixed format: 4-byte big-endian length + BER tag
                if len(header) >= 8 and self._is_huawei_length_prefixed(header):
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _is_huawei_length_prefixed(header: bytes) -> bool:
        """Check if data starts with Huawei 4-byte length prefix + BER tag.

        Format: [4-byte big-endian length] [BER tag byte 0xA0-0xBF or 0x30]
        Example: 00 00 00 EC B4 ... (length=236, tag=0xB4=sgsnPDPRecord)
        """
        if len(header) < 5:
            return False
        rec_len = int.from_bytes(header[:4], "big")
        tag_byte = header[4]
        return 50 < rec_len < 10000 and (tag_byte == 0x30 or 0xA0 <= tag_byte <= 0xBF)

    def get_schema(self, file_path: Path) -> list[str]:
        """Get column names by parsing a sample of the file.

        For ASN.1 files, columns are determined dynamically from
        the record structure.

        Args:
            file_path: Path to the file.

        Returns:
            List of column names found in the first record.
        """
        # Parse first record to determine columns
        result = self.parse(file_path)
        return result.columns

    def parse(self, file_path: Path, **options) -> ParserResult:
        """Parse ASN.1 BER file and extract CDR records.

        Args:
            file_path: Path to the BER file.
            **options: Additional options:
                - cdr_type: Override CDR type detection
                - flatten: Override flatten_nested setting

        Returns:
            ParserResult with CDR records as dictionaries.
        """
        if not file_path.exists():
            raise ParserError(f"File not found: {file_path}", file_path=file_path)

        # Create file metadata
        metadata = FileMetadata.from_path(file_path)
        metadata.compute_checksum()

        # Determine CDR type
        cdr_type = options.get("cdr_type", self._cdr_type)
        if cdr_type == "auto":
            cdr_type = self._detect_cdr_type(file_path)

        # Read file content
        with open(file_path, "rb") as f:
            data = f.read()

        if not data:
            raise InvalidFormatError("File is empty", file_path=file_path)

        # Parse records
        flatten = options.get("flatten", self._flatten_nested)
        records, columns = self._parse_ber_data(data, cdr_type, flatten)

        if not records:
            raise InvalidFormatError(
                "No valid CDR records found in file",
                file_path=file_path,
            )

        # Derive table name from CDR type (ASN.1 files use CDR type as table name)
        # For files like b20251110000007_01890616.dat, use the detected CDR type
        flow_name = cdr_type.upper()
        table_name = sanitize_identifier(flow_name)

        # Create record iterator
        def record_generator() -> Iterator[dict[str, Any]]:
            for record in records:
                yield record

        return ParserResult(
            file_metadata=metadata,
            columns=list(columns),
            flow_name=flow_name,
            table_name=table_name,
            schema_name=cdr_type,
            encoding="binary",
            total_rows=len(records),
            _records_iterator=record_generator(),
        )

    def _detect_cdr_type(self, file_path: Path) -> str:
        """Detect CDR type from filename or content.

        Supports:
        - Explicit names: ggsn_xxx.dat, sgsn_xxx.dat, msc_xxx.dat
        - Content-based detection (primary method for Huawei files)
        - Huawei filename patterns as fallback
        """
        name = file_path.name.lower()
        stem = file_path.stem.lower()

        # Check explicit filename patterns first
        if "ggsn" in name or "gprs" in name or "pgw" in name:
            return "ggsn"
        if "sgsn" in name or "sgw" in name:
            return "sgsn"
        if "msc" in name or "voice" in name or "call" in name:
            return "msc"
        if "tap" in name or "roam" in name:
            return "tap"
        if "sms" in name:
            return "sms"

        # Content-based detection (most reliable for Huawei files)
        try:
            with open(file_path, "rb") as f:
                header = f.read(50)
                if len(header) >= 5:
                    # Check for Huawei 4-byte length-prefixed format first
                    if self._is_huawei_length_prefixed(header):
                        tag_byte = header[4]
                        base_tag = tag_byte - 0xA0 if 0xA0 <= tag_byte <= 0xBF else tag_byte
                        if base_tag == 20:  # sgsnPDPRecord
                            return "sgsn"
                        elif base_tag == 79:  # pGWRecord
                            return "ggsn"
                        elif base_tag == 78:  # sGWRecord
                            return "sgw"
                        return "cdr"

                if len(header) >= 3:
                    # Multi-byte BER tags (0xBF xx)
                    if header[0] == 0xBF:
                        tag_num = header[1] & 0x7F  # Strip high bit
                        if tag_num == 0x4F:  # tag 79 (pGW)
                            return "ggsn"
                        elif tag_num == 0x4E:  # tag 78 (sGW)
                            return "sgw"
                        elif tag_num == 0x15:  # tag 21 (SGSN data service)
                            return "sgsn"
                        elif tag_num == 0x14:  # tag 20 (sgsnPDPRecord)
                            return "sgsn"
                        return "cdr"
                    # Check for SEQUENCE wrapper (0x30) - typically MSC
                    if header[0] == 0x30:
                        return "msc"
        except Exception:
            pass

        # Fallback to filename patterns (less reliable)
        import re
        huawei_pattern = re.match(r'^([a-z])(\d{8,14})', stem)
        if huawei_pattern:
            prefix = huawei_pattern.group(1)
            # Don't assume 'b' means GGSN - let content detection handle it
            if prefix == 's':  # SGSN
                return "sgsn"
            elif prefix == 'm':  # MSC
                return "msc"
            elif prefix == 't':  # TAP
                return "tap"

        # Default to generic CDR
        return "cdr"

    def _parse_ber_data(
        self,
        data: bytes,
        cdr_type: str,
        flatten: bool = True,
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """Parse BER encoded data and extract records.

        Args:
            data: Raw BER bytes.
            cdr_type: Type of CDR for schema selection.
            flatten: Whether to flatten nested structures.

        Returns:
            Tuple of (records list, column names set).
        """
        records = []
        all_columns = set()

        # Try pycrate first if available
        if self._check_pycrate():
            try:
                parsed_records = self._parse_with_pycrate(data, cdr_type)

                for idx, (record_type, fields) in enumerate(parsed_records):
                    # Flatten nested structures if enabled
                    if flatten:
                        fields = self._flatten_dict(fields)

                    # Convert all values to strings for database
                    str_fields = {"__line_number__": idx + 1}
                    str_fields["__record_type__"] = record_type

                    for key, value in fields.items():
                        clean_key = self._sanitize_column_name(key)
                        str_fields[clean_key] = self._value_to_string(value)
                        all_columns.add(clean_key)

                    records.append(str_fields)

                all_columns.add("__line_number__")
                all_columns.add("__record_type__")

                if records:
                    return records, all_columns

            except Exception as e:
                logger.warning(f"Pycrate parsing failed: {e}, falling back to generic BER")

        # Fallback to generic BER parsing
        records, all_columns = self._parse_generic_ber(data, flatten)
        return records, all_columns

    def _parse_with_pycrate(
        self,
        data: bytes,
        cdr_type: str
    ) -> list[tuple[str, dict]]:
        """Parse using pycrate's built-in 3GPP ASN.1 definitions."""
        results = []

        # Check if MSC file with SEQUENCE wrapper
        if cdr_type == "msc" and len(data) > 2 and data[0] == 0x30:
            return self._parse_msc_container(data)

        # Check for Huawei 4-byte length-prefixed container
        if len(data) >= 8 and self._is_huawei_length_prefixed(data[:8]):
            return self._parse_huawei_length_prefixed(data)

        # Standard parsing for GGSN/SGSN (records at top level)
        offset = 0
        while offset < len(data):
            try:
                # Read TLV to get record boundaries
                tag, length, value, consumed = self._read_tlv(data, offset)

                if consumed == 0 or length == 0:
                    break

                # Get the raw record bytes
                record_data = data[offset:offset + consumed]

                # Try to decode with appropriate decoder
                record_type, fields = self._decode_cdr_record(record_data, cdr_type, tag)

                if fields:
                    results.append((record_type, fields))

                offset += consumed

            except Exception as e:
                logger.debug(f"Record parse error at offset {offset}: {e}")
                # Try to find next record
                next_offset = self._find_next_record(data, offset + 1)
                if next_offset == -1 or next_offset >= len(data):
                    break
                offset = next_offset

        return results

    def _parse_msc_container(self, data: bytes) -> list[tuple[str, dict]]:
        """Parse MSC file with SEQUENCE container structure (optimized).

        MSC files have structure:
        - SEQUENCE (0x30)
          - Tag 0 (0xA0): Header
          - Tag 1 (0xA1): Contains actual call records
          - Tag 2 (0xA2): Trailer
        """
        results = []

        # Parse outer SEQUENCE
        outer_tag, outer_len, outer_val, outer_consumed = self._read_tlv(data, 0)
        if outer_tag != 0x30:
            return results

        # Find tag 1 (0xA1) which contains the records
        offset = 0
        while offset < len(outer_val):
            tag, length, value, consumed = self._read_tlv(outer_val, offset)
            if consumed == 0:
                break

            if (tag & 0x1F) == 1:
                # Tag 1 contains call records - decode directly (skip _decode_cdr_record overhead)
                vlen = len(value)
                rec_offset = 0
                _decode = self._decode_msc_record
                _rectype = self._get_msc_record_type
                _results_append = results.append
                while rec_offset < vlen:
                    # Inline TLV read for record boundaries
                    start = rec_offset
                    rt = value[rec_offset]; rec_offset += 1
                    if (rt & 0x1F) == 0x1F:
                        while rec_offset < vlen and (value[rec_offset] & 0x80):
                            rt = (rt << 8) | value[rec_offset]; rec_offset += 1
                        if rec_offset < vlen:
                            rt = (rt << 8) | value[rec_offset]; rec_offset += 1
                    if rec_offset >= vlen:
                        break
                    lb = value[rec_offset]; rec_offset += 1
                    if lb < 0x80:
                        rlen = lb
                    else:
                        nb = lb & 0x7F
                        rlen = 0
                        for _ in range(nb):
                            rlen = (rlen << 8) | value[rec_offset]; rec_offset += 1
                    rec_end = rec_offset + rlen
                    record_data = value[start:rec_end]
                    rec_offset = rec_end

                    try:
                        fields = _decode(record_data, rt)
                        if fields:
                            _results_append((_rectype(rt), fields))
                    except Exception:
                        pass

            offset += consumed

        return results

    def _parse_huawei_length_prefixed(self, data: bytes) -> list[tuple[str, dict]]:
        """Parse Huawei files with 4-byte big-endian length prefix per record.

        Format: [4-byte length][BER-encoded CDR record] repeated.
        Common for SGSN PDP records (tag 0xB4 = sgsnPDPRecord, tag 20).
        Uses hand-coded decoder for speed (~120x faster than pycrate).
        """
        results = []
        offset = 0
        dlen = len(data)

        while offset + 4 < dlen:
            rec_len = int.from_bytes(data[offset:offset + 4], "big")
            if rec_len <= 0 or rec_len > 10000:
                break

            rec_end = offset + 4 + rec_len
            if rec_end > dlen:
                break

            rec_data = data[offset + 4:rec_end]
            offset = rec_end

            if not rec_data:
                continue

            # Hand-coded decoder for all GPRS record types
            try:
                tag_byte = rec_data[0]
                record_type, fields = self._decode_cdr_record(rec_data, "sgsn", tag_byte)
                if fields:
                    results.append((record_type, fields))
            except Exception as e:
                logger.debug(f"Hand-coded decode also failed: {e}")

        return results

    def _normalize_pycrate_sgsn(self, fields: dict) -> dict:
        """Normalize pycrate sgsnPDPRecord output to database column format."""
        result = {"type_call": "data"}

        # TBCD-encoded fields
        if "servedIMSI" in fields:
            result["imsi"] = self._decode_tbcd(fields["servedIMSI"])
        if "servedMSISDN" in fields:
            result["servedmsisdn"] = self._decode_tbcd(fields["servedMSISDN"])
        if "servedIMEI" in fields:
            result["imei"] = self._decode_tbcd(fields["servedIMEI"])
        if "servedIMEISV" in fields:
            result["imei"] = self._decode_tbcd(fields["servedIMEISV"])

        # Simple renames
        _simple_map = {
            "chargingID": "chargingid",
            "accessPointNameNI": "apn",
            "duration": "duration",
            "causeForRecClosing": "causeforrecclosing",
            "recordSequenceNumber": "sequence_number",
            "rATType": "rattype",
            "nodeID": "nodeid",
            "localSequenceNumber": "localsequencenumber",
            "apnSelectionMode": "apnselectionmode",
            "recordType": "recordtype",
        }
        for src, dst in _simple_map.items():
            if src in fields:
                result[dst] = str(fields[src])

        # Timestamp
        if "recordOpeningTime" in fields:
            result["date_appel"] = self._decode_bcd_timestamp(fields["recordOpeningTime"])

        # Hex fields
        if "chargingCharacteristics" in fields:
            result["charging_characteristics"] = fields["chargingCharacteristics"].hex()
        if "chChSelectionMode" in fields:
            result["chchselectionmode"] = str(fields["chChSelectionMode"])
        if "servingNodePLMNIdentifier" in fields:
            result["sgsnplmnidentifier"] = fields["servingNodePLMNIdentifier"].hex()
        if "userLocationInformation" in fields:
            result["userlocationinfo"] = fields["userLocationInformation"].hex()

        # IP addresses
        if "sgsnAddress" in fields:
            result["sgsnaddress"] = self._extract_pycrate_ip(fields["sgsnAddress"])
        if "ggsnAddressUsed" in fields:
            result["ggsnaddressused"] = self._extract_pycrate_ip(fields["ggsnAddressUsed"])
        if "servedPDPAddress" in fields:
            result["pdpaddress"] = self._extract_pycrate_ip(fields["servedPDPAddress"])

        # Traffic volumes
        if "listOfTrafficVolumes" in fields:
            total_up = 0
            total_down = 0
            for vol in fields["listOfTrafficVolumes"]:
                total_up += vol.get("dataVolumeGPRSUplink", 0)
                total_down += vol.get("dataVolumeGPRSDownlink", 0)
            result["datavolumeup"] = str(total_up)
            result["datavolumedo"] = str(total_down)

        # APN OI
        if "accessPointNameOI" in fields:
            result["apnoi"] = str(fields["accessPointNameOI"])

        # PDP type
        if "pdpType" in fields:
            result["pdptype"] = fields["pdpType"].hex()

        # Diagnostics
        if "diagnostics" in fields:
            diag = fields["diagnostics"]
            if isinstance(diag, tuple) and len(diag) == 2:
                result["diagnostics"] = str(diag[1])
            else:
                result["diagnostics"] = str(diag)

        # SGSN-specific fields
        if "sgsnChange" in fields:
            result["sgsnchange"] = str(fields["sgsnChange"])
        if "networkInitiation" in fields:
            result["networkinitiation"] = str(fields["networkInitiation"])
        if "routingArea" in fields:
            val = fields["routingArea"]
            result["routingarea"] = str(int.from_bytes(val, "big")) if isinstance(val, bytes) else str(val)
        if "locationAreaCode" in fields:
            val = fields["locationAreaCode"]
            result["locationareacode"] = str(int.from_bytes(val, "big")) if isinstance(val, bytes) else str(val)
        if "cellIdentifier" in fields:
            val = fields["cellIdentifier"]
            result["cellidentifier"] = str(int.from_bytes(val, "big")) if isinstance(val, bytes) else str(val)
        if "msNetworkCapability" in fields:
            result["msnetworkcapability"] = fields["msNetworkCapability"].hex() if isinstance(fields["msNetworkCapability"], bytes) else str(fields["msNetworkCapability"])

        return result

    def _normalize_pycrate_gprs_generic(self, choice_name: str, fields: dict) -> dict:
        """Generic normalizer for other GPRS record types decoded by pycrate."""
        result = {"type_call": choice_name}
        for key, value in fields.items():
            col_name = self._sanitize_column_name(key)
            result[col_name] = self._value_to_string(value)
        return result

    def _decode_cdr_record(
        self,
        data: bytes,
        cdr_type: str,
        tag: int
    ) -> tuple[str, dict]:
        """Decode a single CDR record.

        Strategy:
        - PGW (tag 79): pycrate 3GPP schema first, hand-coded fallback
        - SGSN (tag 21): hand-coded only (not in 3GPP CHOICE)
        - MSC: hand-coded only (Huawei vendor extensions)
        - TAP3: hand-coded (pycrate TAP3 requires full file context)
        """
        record_type = f"tag_{tag:02x}"
        fields = {}

        try:
            if cdr_type in ("ggsn", "sgw", "sgsn", "cdr"):
                # Hand-coded decoder for all GPRS record types (PGW/SGW/SGSN)
                # Pycrate schema is 120x slower (~12ms vs 0.1ms per record)
                # and the hand-coded decoder handles all Huawei fields correctly
                fields = self._decode_gprs_record(data, tag)
                record_type = self._get_gprs_record_type(tag)

            elif cdr_type == "msc":
                fields = self._decode_msc_record(data, tag)
                record_type = self._get_msc_record_type(tag)
            elif cdr_type == "tap":
                fields = self._decode_tap_record(data)
                record_type = "tapRecord"
            else:
                fields = self._decode_generic_record(data)

        except Exception as e:
            logger.debug(f"Specific decoder failed: {e}, using generic")
            fields = self._decode_generic_record(data)

        return record_type, fields

    def _decode_gprs_with_schema(self, data: bytes) -> dict:
        """Decode GPRS record (PGW/SGW) using pycrate compiled 3GPP TS 32.298 schema.

        This provides type-safe decoding with automatic field naming,
        then normalizes output to match the existing database column format.
        """
        GPRSRecord = _load_gprs_record()
        GPRSRecord.from_ber(data)
        choice_name, raw_fields = GPRSRecord.get_val()

        if choice_name == "sgsnPDPRecord":
            return self._normalize_pycrate_sgsn(raw_fields)
        elif choice_name == "sGWRecord":
            return self._normalize_pycrate_pgw(raw_fields)
        else:
            return self._normalize_pycrate_pgw(raw_fields)

    def _normalize_pycrate_pgw(self, fields: dict) -> dict:
        """Normalize pycrate PGW output to match existing database column format.

        Maps pycrate's standard 3GPP field names to the lowercase column names
        used by the hand-coded decoder, and applies type-specific transformations.
        """
        result = {"type_call": "PGW"}

        # --- TBCD-encoded fields (bytes -> decoded phone/identity string) ---
        if "servedIMSI" in fields:
            result["imsi"] = self._decode_tbcd(fields["servedIMSI"])
        if "servedMSISDN" in fields:
            result["servedmsisdn"] = self._decode_tbcd(fields["servedMSISDN"])
        if "servedIMEI" in fields:
            result["imei"] = self._decode_tbcd(fields["servedIMEI"])
        if "servedIMEISV" in fields:
            result["imei"] = self._decode_tbcd(fields["servedIMEISV"])

        # --- Simple renames (int/str -> str) ---
        _simple_map = {
            "chargingID": "chargingid",
            "accessPointNameNI": "apn",
            "duration": "duration",
            "causeForRecClosing": "causeforrecclosing",
            "recordSequenceNumber": "sequence_number",
            "rATType": "rattype",
            "nodeID": "nodeid",
            "localSequenceNumber": "localsequencenumber",
            "apnSelectionMode": "apnselectionmode",
        }
        for src, dst in _simple_map.items():
            if src in fields:
                result[dst] = str(fields[src])

        # --- Timestamp: recordOpeningTime (BCD bytes -> ISO 8601) ---
        if "recordOpeningTime" in fields:
            result["date_appel"] = self._decode_bcd_timestamp(fields["recordOpeningTime"])

        # --- Hex fields (bytes -> hex string) ---
        if "chargingCharacteristics" in fields:
            result["charging_characteristics"] = fields["chargingCharacteristics"].hex()
        if "chChSelectionMode" in fields:
            result["chchselectionmode"] = str(fields["chChSelectionMode"])
        if "servingNodePLMNIdentifier" in fields:
            result["sgsnplmnidentifier"] = fields["servingNodePLMNIdentifier"].hex()
        if "userLocationInformation" in fields:
            result["userlocationinfo"] = fields["userLocationInformation"].hex()
        if "mSTimeZone" in fields:
            result["mstimezone"] = fields["mSTimeZone"].hex()

        # --- IP addresses (nested CHOICE tuples -> dotted notation) ---
        if "p-GWAddress" in fields:
            result["ggsnaddressused"] = self._extract_pycrate_ip(fields["p-GWAddress"])
        if "servingNodeAddress" in fields and fields["servingNodeAddress"]:
            result["sgsnaddress"] = self._extract_pycrate_ip(fields["servingNodeAddress"][0])
        if "servedPDPPDNAddress" in fields:
            result["pdpaddress"] = self._extract_pycrate_ip(fields["servedPDPPDNAddress"])

        # --- Traffic volumes (list of dicts -> aggregated totals) ---
        if "listOfTrafficVolumes" in fields:
            total_up = 0
            total_down = 0
            for vol in fields["listOfTrafficVolumes"]:
                total_up += vol.get("dataVolumeGPRSUplink", 0)
                total_down += vol.get("dataVolumeGPRSDownlink", 0)
            result["datavolumeup"] = str(total_up)
            result["datavolumedo"] = str(total_down)

        # --- Service data / rating groups ---
        if "listOfServiceData" in fields:
            rating_groups = []
            svc_up = 0
            svc_down = 0
            for svc in fields["listOfServiceData"]:
                if "ratingGroup" in svc:
                    rg = svc["ratingGroup"]
                    if rg not in rating_groups:
                        rating_groups.append(rg)
                svc_up += svc.get("datavolumeFBCUplink", 0)
                svc_down += svc.get("datavolumeFBCDownlink", 0)
            if rating_groups:
                result["rating_group"] = ",".join(str(rg) for rg in rating_groups)
            # Add service data volumes if no traffic volumes present
            if "datavolumeup" not in result and svc_up > 0:
                result["datavolumeup"] = str(svc_up)
                result["datavolumedo"] = str(svc_down)

        # --- PDP type ---
        if "pdpPDNType" in fields:
            result["pdptype"] = fields["pdpPDNType"].hex()

        # --- Serving node type ---
        if "servingNodeType" in fields and fields["servingNodeType"]:
            result["servingnodetype"] = ",".join(str(s) for s in fields["servingNodeType"])

        # --- Diagnostics ---
        if "diagnostics" in fields:
            diag = fields["diagnostics"]
            if isinstance(diag, tuple) and len(diag) == 2:
                result["diagnostics"] = str(diag[1])
            else:
                result["diagnostics"] = str(diag)

        return result

    @staticmethod
    def _extract_pycrate_ip(addr) -> str:
        """Extract IP address from pycrate nested CHOICE tuples.

        Pycrate returns addresses as nested tuples like:
          ('iPBinaryAddress', ('iPBinV4Address', b'\\x0a\\x82\\x0f\\x56'))
        or:
          ('iPAddress', ('iPBinaryAddress', ('iPBinV4Address', b'...')))
        """
        # Recursively unwrap tuples until we find bytes
        while isinstance(addr, tuple) and len(addr) == 2:
            if isinstance(addr[1], bytes):
                ip_bytes = addr[1]
                if len(ip_bytes) == 4:
                    return ".".join(str(b) for b in ip_bytes)
                elif len(ip_bytes) == 16:
                    # IPv6
                    return ":".join(f"{ip_bytes[i]:02x}{ip_bytes[i+1]:02x}" for i in range(0, 16, 2))
                return ip_bytes.hex()
            addr = addr[1]
        return str(addr)

    def _decode_gprs_record(self, data: bytes, tag: int) -> dict:
        """Decode GPRS/GGSN/SGSN record (Huawei format).

        Handles two service types:
        - Tag 21 (0xBF15): SGSN/GGSN data service records -> type_call = "data"
        - Tag 79 (0xBF4F): PGW records -> type_call = "PGW"

        Field mappings based on Huawei CDR specifications.
        """
        fields = {}

        # Determine record type from outer tag
        record_tag = self._get_base_tag(tag)

        # Set type_call based on service tag
        if record_tag == 21:
            fields["type_call"] = "data"
        elif record_tag == 79:
            fields["type_call"] = "PGW"
        elif record_tag == 78:
            fields["type_call"] = "SGW"
        is_sgsn_record = (record_tag == 21)

        # Parse the record content as nested TLV
        _, _, content, _ = self._read_tlv(data, 0)

        offset = 0
        while offset < len(content):
            try:
                field_tag, field_len, field_val, consumed = self._read_tlv(content, offset)
                if consumed == 0:
                    break

                # Get base tag number (strip context-specific class bits)
                base_tag = self._get_base_tag(field_tag)

                # Map tag to database column name based on record type
                if is_sgsn_record:
                    field_name = self._map_sgsn_field(base_tag)
                else:
                    field_name = self._map_pgw_field(base_tag)

                # Special handling for nested structures based on tag
                if base_tag == 4:  # tag 4 -> ggsnAddressUsed (nested 4/0)
                    nested_val = self._extract_nested_address(field_val)
                    fields["ggsnaddressused"] = nested_val
                elif base_tag == 6:  # tag 6 -> sgsnAddress (nested 6/0)
                    nested_val = self._extract_nested_address(field_val)
                    fields["sgsnaddress"] = nested_val
                elif base_tag == 9:  # tag 9 -> pdpAddress (nested 9/0/0)
                    nested_val = self._extract_pdp_address(field_val)
                    fields["pdpaddress"] = nested_val
                elif base_tag == 12:  # tag 12 -> listOfTrafficVolumes
                    # Use appropriate decoder based on record type
                    if is_sgsn_record:
                        traffic_fields = self._decode_traffic_volumes_sgsn(field_val)
                    else:
                        traffic_fields = self._decode_traffic_volumes_pgw(field_val)
                    fields.update(traffic_fields)
                elif base_tag == 34:  # tag 34 -> contains rating_group (nested 34/16/1)
                    rating = self._extract_rating_group(field_val)
                    if rating:
                        fields["rating_group"] = rating
                elif base_tag == 5:  # tag 5 -> chargingid (convert to integer)
                    fields["chargingid"] = str(int.from_bytes(field_val, "big"))
                elif base_tag == 14:  # tag 14 -> duration (convert to integer)
                    fields["duration"] = str(int.from_bytes(field_val, "big"))
                elif base_tag == 17:  # tag 17 -> sequence_number (convert to integer)
                    fields["sequence_number"] = str(int.from_bytes(field_val, "big"))
                elif base_tag == 3:  # tag 3 -> imsi (always TBCD)
                    fields["imsi"] = self._decode_tbcd(field_val)
                elif base_tag == 22:  # tag 22 -> servedmsisdn (always TBCD)
                    fields["servedmsisdn"] = self._decode_tbcd(field_val)
                elif base_tag == 29:  # tag 29 -> imei (always TBCD)
                    fields["imei"] = self._decode_tbcd(field_val)
                elif base_tag == 13:  # tag 13 -> date_appel (BCD timestamp)
                    fields["date_appel"] = self._decode_bcd_timestamp(field_val)
                elif base_tag == 15:  # tag 15 -> causeforrecclosing (integer)
                    fields["causeforrecclosing"] = str(int.from_bytes(field_val, "big"))
                elif base_tag == 24:  # tag 24 -> chchselectionmode (integer)
                    fields["chchselectionmode"] = str(int.from_bytes(field_val, "big"))
                elif base_tag == 30:  # tag 30 -> rattype (integer)
                    fields["rattype"] = str(int.from_bytes(field_val, "big"))
                elif base_tag == 21:  # tag 21 -> localsequencenumber (integer)
                    fields["localsequencenumber"] = str(int.from_bytes(field_val, "big"))
                elif base_tag == 8:  # tag 8 -> recordingentity (hex)
                    fields["recordingentity"] = field_val.hex()
                elif base_tag == 23:  # tag 23 -> charging_characteristics (hex)
                    fields["charging_characteristics"] = field_val.hex()
                elif base_tag == 27:  # tag 27 -> sgsnplmnidentifier (hex/BCD)
                    fields["sgsnplmnidentifier"] = field_val.hex()
                elif base_tag == 0:  # tag 0 -> pdptype (hex)
                    fields["pdptype"] = field_val.hex()
                elif base_tag == 31:  # tag 31 -> served3gpp2meid (hex)
                    fields["served3gpp2meid"] = field_val.hex()
                elif base_tag == 32:  # tag 32 -> userlocationinfo (hex)
                    fields["userlocationinfo"] = field_val.hex()
                elif base_tag == 18:  # tag 18 -> diagnostics
                    if self._is_printable_ascii(field_val):
                        fields["diagnostics"] = field_val.decode("ascii").strip()
                    elif len(field_val) <= 4:
                        fields["diagnostics"] = str(int.from_bytes(field_val, "big"))
                    else:
                        fields["diagnostics"] = field_val.hex()
                elif base_tag == 20:  # tag 20 -> nodeid
                    if self._is_printable_ascii(field_val):
                        fields["nodeid"] = field_val.decode("ascii").strip()
                    else:
                        fields["nodeid"] = field_val.hex()
                elif base_tag == 11:  # tag 11 -> apnoi
                    if self._is_printable_ascii(field_val):
                        fields["apnoi"] = field_val.decode("ascii").strip()
                    else:
                        fields["apnoi"] = field_val.hex()
                elif base_tag == 35:  # tag 35 -> servicedata (hex)
                    if field_val:
                        fields["servicedata"] = field_val.hex()
                elif base_tag == 16:  # tag 16 -> additional service indicator
                    if len(field_val) <= 4:
                        fields["serviceindicator"] = str(int.from_bytes(field_val, "big"))
                    else:
                        fields["serviceindicator"] = field_val.hex()
                elif field_name and field_name != f"field_{field_tag:02x}":
                    # Standard field - decode value
                    field_value = self._decode_field_value(field_tag, field_val)
                    fields[field_name] = field_value

                offset += consumed
            except Exception as e:
                logger.debug(f"Field decode error: {e}")
                break

        return fields

    def _get_base_tag(self, tag: int) -> int:
        """Extract base tag number from context-specific tag.

        Context-specific tags: 0x80 + tag (primitive) or 0xA0 + tag (constructed)
        Multi-byte tags: 0xBF/0x9F + additional bytes for tags >= 31

        BER encoding for multi-byte tags:
        - 2-byte: 0x9F xx or 0xBF xx (tag 31-127, where xx has bit 7 = 0)
        - 3-byte: 0x9F 8x yy or 0xBF 8x yy (tag >= 128, where xx has bit 7 = 1)

        Examples:
        - 0xBF15 -> tag 21 (0x15 = 21)
        - 0xBF4F -> tag 79 (0x4F = 79)
        - 0x9F8102 -> tag 130 ((0x01 & 0x7F) << 7 | 0x02 = 130)
        - 0xBF8102 -> tag 130
        - 0x9F8148 -> tag 200 ((0x01 & 0x7F) << 7 | 0x48 = 200)
        """
        if tag < 0x80:
            return tag
        elif tag < 0xA0:
            # Primitive context-specific [0]-[30]
            return tag - 0x80
        elif tag < 0xBF:
            # Constructed context-specific [0]-[30]
            return tag - 0xA0
        else:
            # Multi-byte tag - extract the tag number from subsequent bytes
            # Handle 3-byte tags: 0x9F81xx or 0xBF81xx (tags 128-255)
            if tag >= 0x9F8100 and tag <= 0x9F81FF:
                # 3-byte tag: 0x9F 81 xx -> tag = (0x01 & 0x7F) << 7 | xx
                return ((tag >> 8) & 0x7F) << 7 | (tag & 0x7F)
            elif tag >= 0xBF8100 and tag <= 0xBF81FF:
                # 3-byte tag: 0xBF 81 xx -> tag = (0x01 & 0x7F) << 7 | xx
                return ((tag >> 8) & 0x7F) << 7 | (tag & 0x7F)
            # Handle 2-byte tags: 0x9Fxx or 0xBFxx (tags 31-127)
            elif tag >= 0x9F00 and tag <= 0x9FFF:
                # 2-byte tag: 0x9F xx -> tag = xx (if bit 7 = 0)
                low_byte = tag & 0xFF
                if low_byte < 0x80:
                    return low_byte
                return tag & 0x7F
            elif tag >= 0xBF00 and tag <= 0xBFFF:
                # 2-byte tag: 0xBF xx -> tag = xx (if bit 7 = 0)
                low_byte = tag & 0xFF
                if low_byte < 0x80:
                    return low_byte
                return tag & 0x7F
            return tag & 0x3F

    def _map_pgw_field(self, base_tag: int) -> str:
        """Map PGW base tag number to database column name.

        Based on Huawei PGW CDR format (service tag 79).
        Includes standard 3GPP TS 32.298 field mappings.
        """
        # Direct field mappings (tag number -> database column)
        mapping = {
            # Standard PGW CDR fields (per user's database schema)
            3: "imsi",
            5: "chargingid",
            7: "apn",
            13: "date_appel",
            14: "duration",
            15: "causeforrecclosing",
            17: "sequence_number",
            22: "servedmsisdn",
            23: "charging_characteristics",
            24: "chchselectionmode",
            27: "sgsnplmnidentifier",
            29: "imei",
            30: "rattype",
            32: "userlocationinfo",

            # Additional common fields (mapped but not in user's primary list)
            0: "pdptype",              # tag 0 - PDP Type (IPv4/IPv6)
            8: "recordingentity",      # tag 8 - Recording network entity
            11: "apnoi",               # tag 11 - APN Operator Identifier
            18: "diagnostics",         # tag 18 - Diagnostics info
            20: "nodeid",              # tag 20 - Node ID
            21: "localsequencenumber", # tag 21 - Local sequence number
            31: "served3gpp2meid",     # tag 31 - 3GPP2 MEID
            35: "servicedata",         # tag 35 - Service data container
        }
        return mapping.get(base_tag, f"field_{base_tag:02x}")

    def _map_sgsn_field(self, base_tag: int) -> str:
        """Map SGSN/GGSN data service (tag 21) field to database column name.

        Based on Huawei SGSN/GGSN CDR format (service tag 21).
        Field mappings per user specification.
        """
        # SGSN/GGSN data service field mappings (tag 21)
        mapping = {
            3: "imsi",
            5: "chargingid",
            7: "apn",
            13: "date_appel",
            14: "duration",
            15: "causeforrecclosing",
            17: "sequence_number",
            22: "servedmsisdn",
            23: "charging_characteristics",
            24: "chchselectionmode",
            27: "sgsnplmnidentifier",
            30: "rattype",
            32: "userlocationinfo",

            # Nested structures for SGSN/GGSN
            # 6/0: sgsnAddress
            # 4/0: ggsnAddressUsed
            # 9/0/0: PDPAddress
            # 12/16/3: DataVolumeUp
            # 12/16/4: DataVolumeDo
        }
        return mapping.get(base_tag, f"field_{base_tag:02x}")

    def _extract_pdp_address(self, data: bytes) -> str:
        """Extract PDP address from nested structure (9/0/0)."""
        # First level: tag 9 contains a constructed sequence
        offset = 0
        while offset < len(data):
            try:
                tag, length, value, consumed = self._read_tlv(data, offset)
                if consumed == 0:
                    break

                base_tag = self._get_base_tag(tag)
                if base_tag == 0:
                    # Found tag 0, now look for inner tag 0 containing IP
                    return self._extract_nested_address(value)

                offset += consumed
            except Exception:
                break

        # Fallback: try direct address extraction
        return self._extract_nested_address(data)

    def _decode_traffic_volumes_pgw(self, data: bytes) -> dict:
        """Decode traffic volumes for PGW records.

        Structure: tag 12 contains SEQUENCE OF records
        Each SEQUENCE contains:
        - tag 3 (0x83): DataVolumeUp
        - tag 4 (0x84): DataVolumeDo (DataVolumeDown)
        - tag 5 (0x85): changeCondition
        - tag 6 (0x86): changeTime
        - May also contain service data containers with rating_group
        """
        fields = {}
        total_up = 0
        total_down = 0
        rating_groups = []

        # Traffic volumes is a SEQUENCE OF
        offset = 0
        while offset < len(data):
            try:
                # Each entry is a SEQUENCE (tag 0x30)
                seq_tag, seq_len, seq_val, seq_consumed = self._read_tlv(data, offset)
                if seq_consumed == 0:
                    break

                # Parse fields within the SEQUENCE
                inner_offset = 0
                while inner_offset < len(seq_val):
                    inner_tag, inner_len, inner_val, inner_consumed = self._read_tlv(seq_val, inner_offset)
                    if inner_consumed == 0:
                        break

                    base_inner_tag = self._get_base_tag(inner_tag)

                    # Direct volume tags in SEQUENCE
                    if base_inner_tag == 3:  # dataVolumeUp (tag 3 / 0x83)
                        total_up += int.from_bytes(inner_val, "big")
                    elif base_inner_tag == 4:  # dataVolumeDo (tag 4 / 0x84)
                        total_down += int.from_bytes(inner_val, "big")
                    elif base_inner_tag == 16:  # Service data container (tag 16)
                        # Parse service data for rating_group and additional volumes
                        svc_offset = 0
                        while svc_offset < len(inner_val):
                            svc_tag, svc_len, svc_val, svc_consumed = self._read_tlv(inner_val, svc_offset)
                            if svc_consumed == 0:
                                break

                            svc_base_tag = self._get_base_tag(svc_tag)

                            if svc_base_tag == 1:  # rating_group
                                rg = int.from_bytes(svc_val, "big")
                                if rg not in rating_groups:
                                    rating_groups.append(rg)
                            elif svc_base_tag == 3:  # dataVolumeUp in service data
                                total_up += int.from_bytes(svc_val, "big")
                            elif svc_base_tag == 4:  # dataVolumeDo in service data
                                total_down += int.from_bytes(svc_val, "big")

                            svc_offset += svc_consumed

                    inner_offset += inner_consumed

                offset += seq_consumed
            except Exception:
                break

        fields["datavolumeup"] = str(total_up)
        fields["datavolumedo"] = str(total_down)
        if rating_groups:
            fields["rating_group"] = ",".join(str(rg) for rg in rating_groups)

        return fields

    def _decode_traffic_volumes_sgsn(self, data: bytes) -> dict:
        """Decode traffic volumes for SGSN/GGSN data service records (tag 21).

        Structure: tag 12 contains SEQUENCE OF records
        Each SEQUENCE contains tag 16 (service data) with:
        - tag 3: DataVolumeUp (path 12/16/3)
        - tag 4: DataVolumeDo (path 12/16/4)
        """
        fields = {}
        total_up = 0
        total_down = 0
        rating_groups = []

        # Traffic volumes is a SEQUENCE OF
        offset = 0
        while offset < len(data):
            try:
                # Each entry is a SEQUENCE (tag 0x30)
                seq_tag, seq_len, seq_val, seq_consumed = self._read_tlv(data, offset)
                if seq_consumed == 0:
                    break

                # Parse fields within the SEQUENCE
                inner_offset = 0
                while inner_offset < len(seq_val):
                    inner_tag, inner_len, inner_val, inner_consumed = self._read_tlv(seq_val, inner_offset)
                    if inner_consumed == 0:
                        break

                    base_inner_tag = self._get_base_tag(inner_tag)

                    # For SGSN/GGSN (tag 21), volumes are inside tag 16 (service data)
                    if base_inner_tag == 16:  # Service data container (tag 16)
                        # Parse service data for DataVolumeUp (tag 3) and DataVolumeDo (tag 4)
                        svc_offset = 0
                        while svc_offset < len(inner_val):
                            svc_tag, svc_len, svc_val, svc_consumed = self._read_tlv(inner_val, svc_offset)
                            if svc_consumed == 0:
                                break

                            svc_base_tag = self._get_base_tag(svc_tag)

                            if svc_base_tag == 3:  # DataVolumeUp (12/16/3)
                                total_up += int.from_bytes(svc_val, "big")
                            elif svc_base_tag == 4:  # DataVolumeDo (12/16/4)
                                total_down += int.from_bytes(svc_val, "big")
                            elif svc_base_tag == 1:  # rating_group
                                rg = int.from_bytes(svc_val, "big")
                                if rg not in rating_groups:
                                    rating_groups.append(rg)

                            svc_offset += svc_consumed

                    # Also check for direct volume tags (fallback for other formats)
                    elif base_inner_tag == 3:  # dataVolumeUp direct
                        total_up += int.from_bytes(inner_val, "big")
                    elif base_inner_tag == 4:  # dataVolumeDo direct
                        total_down += int.from_bytes(inner_val, "big")

                    inner_offset += inner_consumed

                offset += seq_consumed
            except Exception:
                break

        fields["datavolumeup"] = str(total_up)
        fields["datavolumedo"] = str(total_down)
        if rating_groups:
            fields["rating_group"] = ",".join(str(rg) for rg in rating_groups)

        return fields

    def _extract_rating_group(self, data: bytes) -> str:
        """Extract rating group from service data (tag 34/16/1)."""
        rating_groups = []

        # Parse through the service data containers
        offset = 0
        while offset < len(data):
            try:
                tag, length, value, consumed = self._read_tlv(data, offset)
                if consumed == 0:
                    break

                base_tag = self._get_base_tag(tag)

                if base_tag == 16:  # Service data container
                    # Look for tag 1 (rating group) inside
                    inner_offset = 0
                    while inner_offset < len(value):
                        inner_tag, inner_len, inner_val, inner_consumed = self._read_tlv(value, inner_offset)
                        if inner_consumed == 0:
                            break

                        inner_base_tag = self._get_base_tag(inner_tag)
                        if inner_base_tag == 1:  # rating_group
                            rg = int.from_bytes(inner_val, "big")
                            if rg not in rating_groups:
                                rating_groups.append(rg)

                        inner_offset += inner_consumed

                offset += consumed
            except Exception:
                break

        return ",".join(str(rg) for rg in rating_groups) if rating_groups else ""

    def _decode_traffic_volumes(self, data: bytes) -> dict:
        """Decode traffic volumes to extract DataVolumeUp and DataVolumeDo."""
        fields = {}
        total_up = 0
        total_down = 0

        # Traffic volumes is a SEQUENCE OF
        offset = 0
        while offset < len(data):
            try:
                # Each entry is a SEQUENCE
                seq_tag, seq_len, seq_val, seq_consumed = self._read_tlv(data, offset)
                if seq_consumed == 0:
                    break

                # Parse fields within the sequence
                inner_offset = 0
                while inner_offset < len(seq_val):
                    inner_tag, inner_len, inner_val, inner_consumed = self._read_tlv(seq_val, inner_offset)
                    if inner_consumed == 0:
                        break

                    # Tag 0x84 = dataVolumeUp, Tag 0x85 = dataVolumeDo
                    if inner_tag == 0x84:
                        total_up += int.from_bytes(inner_val, "big")
                    elif inner_tag == 0x85:
                        total_down += int.from_bytes(inner_val, "big")

                    inner_offset += inner_consumed

                offset += seq_consumed
            except Exception:
                break

        fields["dataVolumeUp"] = str(total_up)
        fields["dataVolumeDo"] = str(total_down)
        return fields

    def _extract_nested_address(self, data: bytes) -> str:
        """Extract IP address from nested address structure."""
        # Try to find the IP address in nested TLV
        offset = 0
        while offset < len(data):
            try:
                tag, length, value, consumed = self._read_tlv(data, offset)
                if consumed == 0:
                    break

                # Tag 0x80 often contains the IP address
                if tag == 0x80 and length == 4:
                    # IPv4 address
                    return ".".join(str(b) for b in value)
                elif tag == 0x80 and length == 16:
                    # IPv6 address
                    return value.hex()

                offset += consumed
            except Exception:
                break

        # Fallback: return as hex
        return data.hex()

    # Cache field mappings to avoid re-creating dicts per record
    _msc_mapping_cache: dict[int, dict] = {}

    def _decode_msc_record(self, data: bytes, tag: int) -> dict:
        """Decode MSC record (Huawei format) - optimized hot path.

        Handles MSC service types based on outer record tag:
        - Tag 0 (0xA0): MO, Tag 1 (0xA1): MT, Tag 4 (0xA4): CF
        - Tag 6 (0xA6): SMSMO, Tag 7 (0xA7): SMSMT, Tag 100: CAMEL
        """
        fields = {}

        # Get base tag (inlined for speed)
        record_tag = tag & 0x1F if tag < 0x100 else self._get_base_tag(tag)
        fields["type_call"] = self._get_msc_service_type(record_tag)

        # Cached field mapping
        if record_tag not in self._msc_mapping_cache:
            self._msc_mapping_cache[record_tag] = self._get_msc_field_mapping(record_tag)
        field_mapping = self._msc_mapping_cache[record_tag]

        # Inline outer TLV read to get content
        dlen = len(data)
        off = 0
        # Skip outer tag
        b = data[off]; off += 1
        if (b & 0x1F) == 0x1F:
            while off < dlen and (data[off] & 0x80):
                off += 1
            off += 1
        # Read outer length
        lb = data[off]; off += 1
        if lb < 0x80:
            pass
        elif lb == 0x81:
            off += 1
        elif lb == 0x82:
            off += 2
        content = data[off:]

        # Single pass: inline TLV scan + decode
        clen = len(content)
        off = 0
        raw_fields = {}
        while off < clen:
            # Inline _read_tlv for inner fields
            start = off
            ft = content[off]; off += 1
            if (ft & 0x1F) == 0x1F:
                while off < clen and (content[off] & 0x80):
                    ft = (ft << 8) | content[off]; off += 1
                if off < clen:
                    ft = (ft << 8) | content[off]; off += 1
            if off >= clen:
                break
            lb = content[off]; off += 1
            if lb < 0x80:
                flen = lb
            else:
                nb = lb & 0x7F
                flen = 0
                for _ in range(nb):
                    flen = (flen << 8) | content[off]; off += 1
            fval = content[off:off + flen]
            off += flen

            # Get base tag (inline)
            if ft < 0x100:
                bt = ft & 0x1F
            elif ft < 0x10000:
                bt = ft & 0xFF
                if bt >= 0x80:
                    bt = bt & 0x7F
            else:
                bt = self._get_base_tag(ft)

            raw_fields[bt] = (ft, fval)

        # Decode mapped fields
        for bt, field_name in field_mapping.items():
            if bt in raw_fields:
                ft, fval = raw_fields[bt]
                fields[field_name] = self._decode_msc_field_value(field_name, bt, ft, fval)

        if "answertime" in fields:
            fields["date_appel"] = fields["answertime"]

        return fields

    def _get_msc_service_type(self, record_tag: int) -> str:
        """Get MSC service type name from record tag."""
        service_types = {
            0: "MO",        # Mobile Originated Call
            1: "MT",        # Mobile Terminated Call
            3: "INCGW",     # Incoming Gateway Record
            4: "CF",        # Call Forward
            5: "TRANSIT",   # Transit Record
            6: "SMSMO",     # SMS Mobile Originated
            7: "SMSMT",     # SMS Mobile Terminated
            10: "LOCUPD",   # Location Update Record
            100: "CAMEL",   # CAMEL/IN Service Record
        }
        return service_types.get(record_tag, f"MSC_{record_tag}")

    def _get_msc_field_mapping(self, record_tag: int) -> dict:
        """Get field tag to column name mapping based on MSC service type."""

        # MO (Mobile Originated Call) - record tag 0
        mo_mapping = {
            1: "imsi",
            2: "imei",
            4: "callingnumber",
            5: "callednumber",
            8: "roamingnumber",
            10: "mscincomingroute",
            11: "mscoutgoingroute",
            12: "location",
            23: "answertime",
            25: "callduration",
            30: "causeforterm",
            33: "sequencenumber",
            37: "servicekey",
            38: "networkcallreference",
            52: "levelofcamelservice",
            61: "systemtype",
            142: "original_called_number",
            207: "cameldestination",
        }

        # MT (Mobile Terminated Call) - record tag 1
        mt_mapping = {
            1: "imsi",
            2: "imei",
            3: "callednumber",
            4: "callingnumber",
            7: "mscincomingroute",
            8: "mscoutgoingroute",
            9: "location",
            20: "answertime",
            21: "releasetime",
            22: "callduration",
            30: "sequencenumber",
            33: "networkcallreference",
            45: "servicekey",
            46: "systemtype",
            154: "levelofcamelservice",
            160: "roamingnumber",
        }

        # CF (Call Forward) - record tag 4
        # Based on actual CDR structure analysis:
        # Tag 1 (0x81) = imsi, Tag 2 (0x82) = callednumber, Tag 3 (0x83) = original_called_number
        # Tag 4 (0xA4) = mscincomingroute, Tag 5 (0xA5) = mscoutgoingroute
        # Tag 7 (0x87) = answertime, Tag 8 (0x88) = releasetime, Tag 9 (0x89) = callduration
        # Tag 12 (0xAC) = location
        # Multi-byte tags: 0xBF8102 (base 130) = imei, 0xBF8105 (base 133) = callingnumber
        # 0x9F8148 (base 200) = networkcallreference
        cf_mapping = {
            1: "imsi",
            2: "callednumber",
            3: "original_called_number",
            4: "mscincomingroute",
            5: "mscoutgoingroute",
            7: "answertime",
            8: "releasetime",
            9: "callduration",
            11: "causeforterm",
            12: "location",
            # Tag 130 (0xBF8102) and 133 (0xBF8105) appear to be status codes, not phone numbers
            200: "networkcallreference",  # 0x9F8148 -> base tag 200
            161: "sequencenumber",    # 0x9F8161
            195: "systemtype",        # 0x9F8143
        }

        # SMSMO (SMS Mobile Originated) - record tag 6
        # Based on actual CDR structure analysis:
        # Tag 1 = imsi, Tag 2 = imei, Tag 3 = callingnumber
        # Tag 5 = service_center, Tag 6 = recording_entity, Tag 7 = location
        # Tag 9 = answertime, Tag 12 = callednumber, Tag 14 = systemtype
        smsmo_mapping = {
            1: "imsi",
            2: "imei",
            3: "callingnumber",
            5: "service_center",
            6: "recording_entity",
            7: "location",
            8: "smsresult",           # Tag 8 = smsresult
            9: "answertime",
            12: "callednumber",
            14: "systemtype",
            199: "sequencenumber",    # 0x9F8147
        }

        # SMSMT (SMS Mobile Terminated) - record tag 7
        # Based on actual CDR structure analysis:
        # Tag 1 = service_center, Tag 2 = imsi, Tag 3 = imei (optional)
        # Tag 4 = callednumber, Tag 6 = recording_entity, Tag 7 = location
        # Tag 8 = answertime, Tag 11 = smsresult
        # Tag 199 (0x9F8147) = sequencenumber, Tag 201 (0x9F8149) = callingnumber
        smsmt_mapping = {
            1: "service_center",
            2: "imsi",
            3: "imei",
            4: "callednumber",
            6: "recording_entity",
            7: "location",
            8: "answertime",
            11: "smsresult",
            195: "systemtype",        # 0x9F8143
            199: "sequencenumber",    # 0x9F8147
            201: "callingnumber",     # 0x9F8149
        }

        # INCGW (Incoming Gateway Record) - record tag 3
        # Similar structure to CF, for calls coming from external networks
        incgw_mapping = {
            1: "callingnumber",
            2: "callednumber",
            3: "original_called_number",
            4: "mscincomingroute",
            5: "mscoutgoingroute",
            7: "answertime",
            8: "releasetime",
            9: "callduration",
            11: "causeforterm",
            12: "location",
            160: "roamingnumber",         # 0x9F8120
            195: "systemtype",            # 0x9F8143
            199: "sequencenumber",        # 0x9F8147
            200: "networkcallreference",  # 0x9F8148
        }

        # TRANSIT - record tag 5
        # Transit/tandem call records
        transit_mapping = {
            1: "callingnumber",
            2: "callednumber",
            4: "mscincomingroute",
            5: "mscoutgoingroute",
            7: "answertime",
            8: "releasetime",
            9: "callduration",
            11: "causeforterm",
            12: "location",
            195: "systemtype",
            199: "sequencenumber",
            200: "networkcallreference",
        }

        # LOCUPD (Location Update Record) - record tag 10
        # Location updates for subscribers
        locupd_mapping = {
            1: "imsi",
            2: "imei",
            7: "location",
            9: "answertime",
            195: "systemtype",
            199: "sequencenumber",
        }

        mappings = {
            0: mo_mapping,
            1: mt_mapping,
            3: incgw_mapping,
            4: cf_mapping,
            5: transit_mapping,
            6: smsmo_mapping,
            7: smsmt_mapping,
            10: locupd_mapping,
        }

        return mappings.get(record_tag, mo_mapping)  # Default to MO mapping

    def _decode_msc_field_value(self, field_name: str, base_tag: int, field_tag: int, field_val: bytes):
        """Decode MSC field value based on field type."""
        # Timestamp fields (BCD encoded)
        timestamp_fields = {"answertime", "releasetime"}
        if field_name in timestamp_fields:
            return self._decode_bcd_timestamp(field_val)

        # TBCD encoded fields (phone numbers, IMSI, IMEI)
        # These may have nested structures (tag + value) in some record types
        tbcd_fields = {"imsi", "imei", "callingnumber", "callednumber", "roamingnumber",
                       "original_called_number", "cameldestination", "service_center"}
        if field_name in tbcd_fields:
            # Check for GSM alphanumeric address (TOA byte with type-of-number=101)
            # Only applies to phone number fields that carry a TOA byte (AddressString).
            # IMEI and IMSI are pure TBCD without TOA — must NOT apply this check.
            address_fields = {"callingnumber", "callednumber", "roamingnumber",
                              "original_called_number", "cameldestination", "service_center"}
            if field_name in address_fields and len(field_val) >= 2 and (field_val[0] & 0x70) == 0x50:
                # TOA byte indicates alphanumeric type-of-number (bits 6-4 = 101)
                # Remaining bytes are nibble-swapped ASCII
                chars = []
                for b in field_val[1:]:
                    swapped = ((b & 0x0F) << 4) | ((b >> 4) & 0x0F)
                    if 0x20 <= swapped < 0x7F:
                        chars.append(chr(swapped))
                if chars:
                    return "".join(chars).strip()
            # Check for nested TLV structure (e.g., CF/SMS records have 0x80/0x83 wrappers)
            if len(field_val) >= 2 and field_val[0] in (0x80, 0x81, 0x82, 0x83, 0x84, 0x85):
                # Try to extract the inner value
                inner_tag, inner_len, inner_val, consumed = self._read_tlv(field_val, 0)
                if inner_val and len(inner_val) >= 5:  # Valid phone number length
                    # Also check if inner value is alphanumeric
                    if self._is_printable_ascii(inner_val):
                        return inner_val.decode("ascii").strip()
                    return self._decode_tbcd(inner_val)
            return self._decode_tbcd(field_val)

        # Hex bitmask fields
        hex_fields = {"levelofcamelservice"}
        if field_name in hex_fields:
            return field_val.hex()

        # Integer fields
        integer_fields = {"callduration", "sequencenumber", "causeforterm", "servicekey",
                          "systemtype", "smsresult"}
        if field_name in integer_fields:
            return str(int.from_bytes(field_val, "big"))

        # Routes and network references - may have nested TLV structure with ASCII inside
        # Example: 81 0b 4d43524e435f4e4f4b4941 = tag 0x81, len 0x0b, "MCRNC_NOKIA"
        if field_name in {"mscincomingroute", "mscoutgoingroute", "networkcallreference",
                          "recording_entity"}:
            extracted = self._extract_ascii_from_nested(field_val)
            if extracted:
                return extracted
            # Fallback to hex if extraction fails
            return field_val.hex()

        # Location field - nested TLV with LAC (tag 0x80) and CI (tag 0x81)
        if field_name == "location":
            if self._is_printable_ascii(field_val):
                return field_val.decode("ascii").strip()
            # Try to decode as LAC-CI nested TLV
            try:
                lac = None
                ci = None
                off = 0
                while off < len(field_val) - 1:
                    t = field_val[off]
                    l = field_val[off + 1]
                    v = field_val[off + 2:off + 2 + l]
                    if t == 0x80 and l >= 2:
                        lac = int.from_bytes(v, "big")
                    elif t == 0x81 and l >= 2:
                        ci = int.from_bytes(v, "big")
                    off += 2 + l
                if lac is not None and ci is not None:
                    return f"{lac}-{ci}"
                elif lac is not None:
                    return str(lac)
            except Exception:
                pass
            return field_val.hex()

        # Default: use generic decoder
        return self._decode_field_value(field_tag, field_val)

    def _extract_ascii_from_nested(self, data: bytes) -> str:
        """Extract ASCII string from nested TLV structure.

        Handles cases where routes/references are wrapped in a TLV:
        Example: 81 0b 4d43524e435f4e4f4b4941
                 tag=0x81, len=0x0b (11), value="MCRNC_NOKIA"
        """
        if not data or len(data) < 2:
            # Try direct ASCII
            if self._is_printable_ascii(data):
                return data.decode("ascii").strip()
            return ""

        # Check if first byte looks like a tag (0x80-0x9F for primitive context-specific)
        first_byte = data[0]
        if 0x80 <= first_byte <= 0x9F:
            # This looks like a nested TLV
            try:
                tag, length, value, consumed = self._read_tlv(data, 0)
                if value and self._is_printable_ascii(value):
                    return value.decode("ascii").strip()
                # If inner value is not ASCII, might have another level of nesting
                if value and len(value) > 2:
                    inner_result = self._extract_ascii_from_nested(value)
                    if inner_result:
                        return inner_result
            except Exception:
                pass

        # Try direct ASCII decode
        if self._is_printable_ascii(data):
            return data.decode("ascii").strip()

        return ""

    def _decode_tap_record(self, data: bytes) -> dict:
        """Decode TAP3 record."""
        fields = {}

        _, _, content, _ = self._read_tlv(data, 0)

        offset = 0
        while offset < len(content):
            try:
                field_tag, field_len, field_val, consumed = self._read_tlv(content, offset)
                if consumed == 0:
                    break

                field_name = self._get_tap_field_name(field_tag)
                field_value = self._decode_field_value(field_tag, field_val)
                fields[field_name] = field_value

                offset += consumed
            except Exception:
                break

        return fields

    def _decode_generic_record(self, data: bytes) -> dict:
        """Generic record decoder without specific field mapping."""
        fields = {}

        _, _, content, _ = self._read_tlv(data, 0)

        offset = 0
        field_num = 0
        while offset < len(content):
            try:
                field_tag, field_len, field_val, consumed = self._read_tlv(content, offset)
                if consumed == 0:
                    break

                field_name = f"field_{field_tag:02x}"
                field_value = self._decode_field_value(field_tag, field_val)
                fields[field_name] = field_value

                offset += consumed
                field_num += 1
            except Exception:
                break

        return fields

    def _get_gprs_record_type(self, tag: int) -> str:
        """Get GPRS record type name from tag."""
        types = {
            0xA0: "sgsnPDPRecord",
            0xA1: "ggsnPDPRecord",
            0xA2: "sgsnMMRecord",
            0xA3: "sgsnSMORecord",
            0xA4: "sgsnSMTRecord",
            0xA5: "sgsnMTLCSRecord",
            0xA6: "sgsnMOLCSRecord",
            0xA7: "sgsnNILCSRecord",
            0xA8: "egsnPDPRecord",
            0xA9: "sgsnMBMSRecord",
            0xAA: "ggsnMBMSRecord",
            0xAB: "sGWRecord",
            0xAC: "pGWRecord",
        }
        return types.get(tag, f"gprsRecord_{tag:02x}")

    def _get_msc_record_type(self, tag: int) -> str:
        """Get MSC record type name from tag."""
        types = {
            0xA0: "moCallRecord",
            0xA1: "mtCallRecord",
            0xA2: "roamingRecord",
            0xA3: "incGatewayRecord",
            0xA4: "outGatewayRecord",
            0xA5: "transitRecord",
            0xA6: "moSMSRecord",
            0xA7: "mtSMSRecord",
            0xA8: "ssActionRecord",
            0xA9: "hlrIntRecord",
            0xAA: "commonEquipRecord",
        }
        return types.get(tag, f"mscRecord_{tag:02x}")

    def _get_gprs_field_name(self, tag: int) -> str:
        """Map GPRS field tag to name (Huawei PGW/GGSN/SGSN format).

        Mapping based on actual Huawei CDR file analysis.
        Column names match the target database schema (lowercase).

        Tag 79 (0xBF4F) = PGW record
        Tag 21 (0xBF15) = SGSN/GGSN record
        """
        # Get base tag number first
        base_tag = self._get_base_tag(tag)

        # Use the centralized mapping
        field_name = self._map_pgw_field(base_tag)
        if field_name != f"field_{base_tag:02x}":
            return field_name

        # Fallback for hex-based tags (legacy support)
        fields = {
            # Direct fields (context-specific primitive tags)
            0x83: "imsi",                     # tag 3 - Served IMSI (TBCD)
            0x85: "chargingid",               # tag 5 - Charging ID
            0x87: "apn",                      # tag 7 - Access Point Name (ASCII)
            0x8D: "date_appel",               # tag 13 - Record opening time
            0x8E: "duration",                 # tag 14 - Duration (seconds)
            0x8F: "causeforrecclosing",       # tag 15 - Cause for record closing
            0x91: "sequence_number",          # tag 17 - Local sequence number
            0x96: "servedmsisdn",             # tag 22 - Served MSISDN (TBCD)
            0x97: "charging_characteristics", # tag 23 - Charging characteristics
            0x98: "chchselectionmode",        # tag 24 - Charging selection mode
            0x9B: "sgsnplmnidentifier",       # tag 27 - SGSN PLMN ID
            0x9D: "imei",                     # tag 29 - IMEI (TBCD)
            0x9E: "rattype",                  # tag 30 - RAT Type
            0xA0: "userlocationinfo",         # tag 32 - User location info

            # Nested structures (context-specific constructed tags)
            0xA4: "ggsnaddressused",          # tag 4/0 - GGSN Address
            0xA6: "sgsnaddress",              # tag 6/0 - SGSN Address
            0xA9: "pdpaddress",               # tag 9/0/0 - PDP Address

            # Traffic volumes (tag 12/16/x)
            0xAC: "listoftrafficvolumes",     # tag 12 - contains DataVolumeUp/Do

            # Multi-byte tags
            0x9F21: "rating_group",           # tag 34/16/1 - Rating group

            # Record wrappers
            0xBF15: "record_sgsn",            # tag 21 - SGSN/GGSN record
            0xBF4F: "record_pgw",             # tag 79 - PGW record
        }
        return fields.get(tag, f"field_{tag:02x}")

    def _get_msc_field_name(self, tag: int) -> str:
        """Map MSC field tag to name (3GPP TS 32.298)."""
        fields = {
            0x80: "recordType",
            0x81: "servedIMSI",
            0x82: "servedIMEI",
            0x83: "servedMSISDN",
            0x84: "callingNumber",
            0x85: "calledNumber",
            0x86: "translatedNumber",
            0x87: "connectedNumber",
            0x88: "roamingNumber",
            0x89: "recordingEntity",
            0x8A: "mscIncomingROUTE",
            0x8B: "mscOutgoingROUTE",
            0x8C: "location",
            0x8D: "changeOfLocation",
            0x8E: "basicService",
            0x8F: "transparencyIndicator",
            0x90: "changeOfService",
            0x91: "supplServicesUsed",
            0x92: "aocParameters",
            0x93: "changeOfAOCParms",
            0x94: "msClassmark",
            0x95: "changeOfMsClassmark",
            0x96: "seizureTime",
            0x97: "answerTime",
            0x98: "releaseTime",
            0x99: "callDuration",
            0x9A: "radioChanRequested",
            0x9B: "radioChanUsed",
            0x9C: "changeOfRadioChan",
            0x9D: "causeForTerm",
            0x9E: "diagnostics",
            0x9F: "callReference",
            0xA0: "sequenceNumber",
            0xA1: "additionalChgInfo",
            0xA2: "recordExtensions",
            0xA3: "gsm_SCFAddress",
            0xA4: "serviceKey",
            0xA5: "networkCallReference",
            0xA6: "mSCAddress",
        }
        return fields.get(tag, f"field_{tag:02x}")

    def _get_tap_field_name(self, tag: int) -> str:
        """Map TAP3 field tag to name (GSM TD.57)."""
        fields = {
            0x80: "sender",
            0x81: "recipient",
            0x82: "fileSequenceNumber",
            0x83: "fileCreationTimeStamp",
            0x84: "transferCutOffTimeStamp",
            0x85: "fileAvailableTimeStamp",
            0x86: "specificationVersionNumber",
            0x87: "releaseVersionNumber",
            0x88: "rapFileSequenceNumber",
            0x89: "operatorSpecInformation",
            0xA0: "callEventDetails",
            0xA1: "auditControlInfo",
            0xA2: "batchControlInfo",
            0xA3: "accountingInfo",
            0xA4: "networkInfo",
            0xA5: "messageDescriptionInfo",
        }
        return fields.get(tag, f"field_{tag:02x}")

    def _decode_field_value(self, tag: int, data: bytes) -> Any:
        """Decode field value based on tag and content."""
        if not data:
            return ""

        # Check if constructed (nested)
        if tag & 0x20:
            # Nested structure - decode recursively
            nested = {}
            offset = 0
            idx = 0
            while offset < len(data):
                try:
                    sub_tag, sub_len, sub_val, consumed = self._read_tlv(data, offset)
                    if consumed == 0:
                        break
                    nested[f"item_{idx}"] = self._decode_field_value(sub_tag, sub_val)
                    offset += consumed
                    idx += 1
                except Exception:
                    break
            return nested if nested else data.hex()

        # Primitive types
        # Check if printable ASCII
        if self._is_printable_ascii(data):
            return data.decode("ascii").strip()

        # Try as TBCD (telephony BCD) - used for IMSI, MSISDN
        if self._looks_like_tbcd(data):
            return self._decode_tbcd(data)

        # Try as integer for small values
        if len(data) <= 4:
            return int.from_bytes(data, "big")

        # Try as timestamp (common ASN.1 formats)
        if len(data) in (6, 7, 8) and self._looks_like_timestamp(data):
            return self._decode_timestamp(data)

        # Return as hex string
        return data.hex()

    def _is_printable_ascii(self, data: bytes) -> bool:
        """Check if bytes are printable ASCII."""
        if not data:
            return False
        return all(0x20 <= b < 0x7F or b in (0x09, 0x0A, 0x0D) for b in data)

    def _looks_like_tbcd(self, data: bytes) -> bool:
        """Check if data looks like TBCD encoded number."""
        if not data or len(data) > 10:
            return False
        return all((b & 0x0F) <= 0x0F and ((b >> 4) & 0x0F) <= 0x0F for b in data)

    # Fast TBCD nibble -> char lookup
    _TBCD_CHARS = "0123456789ABCDE\x00"

    def _decode_tbcd(self, data: bytes) -> str:
        """Decode TBCD (Telephony BCD) string."""
        tc = self._TBCD_CHARS
        parts = []
        for b in data:
            low = b & 0x0F
            high = (b >> 4) & 0x0F
            if low != 0x0F:
                parts.append(tc[low])
            if high != 0x0F:
                parts.append(tc[high])
        return "".join(parts)

    def _looks_like_timestamp(self, data: bytes) -> bool:
        """Check if data might be a timestamp."""
        if len(data) < 6:
            return False
        # Check if first bytes could be year/month/day
        if data[0] > 99 or data[1] > 12 or data[2] > 31:
            return False
        return True

    def _decode_timestamp(self, data: bytes) -> str:
        """Decode timestamp from bytes.

        Supports two formats:
        1. BCD format: Each byte represents two digits (YYMMDDHHMMSS + timezone)
        2. Binary format: Each byte is a numeric value
        """
        try:
            if len(data) >= 7:
                # Check if BCD format (bytes are BCD encoded)
                if self._looks_like_bcd_timestamp(data):
                    return self._decode_bcd_timestamp(data)

                # Binary format: YYMMDDHHMMSS with timezone
                year = 2000 + data[0] if data[0] < 50 else 1900 + data[0]
                month = data[1]
                day = data[2]
                hour = data[3]
                minute = data[4]
                second = data[5]
                return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}"
            elif len(data) == 6:
                # Compact format
                year = 2000 + data[0]
                month = data[1]
                day = data[2]
                hour = data[3]
                minute = data[4]
                second = data[5]
                return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}"
        except Exception:
            pass
        return data.hex()

    def _looks_like_bcd_timestamp(self, data: bytes) -> bool:
        """Check if data looks like a BCD-encoded timestamp."""
        if len(data) < 6:
            return False
        # In BCD, each nibble should be 0-9
        # Year byte should be 20-29 (for 2020-2029) in hex
        # Month should be 01-12 in hex
        # Day should be 01-31 in hex
        try:
            year = int(f"{data[0]:02x}")
            month = int(f"{data[1]:02x}")
            day = int(f"{data[2]:02x}")
            hour = int(f"{data[3]:02x}")
            minute = int(f"{data[4]:02x}")
            second = int(f"{data[5]:02x}")
            return (
                20 <= year <= 99
                and 1 <= month <= 12
                and 1 <= day <= 31
                and 0 <= hour <= 23
                and 0 <= minute <= 59
                and 0 <= second <= 59
            )
        except ValueError:
            return False

    # Fast BCD byte -> decimal lookup table
    _BCD = [((b >> 4) * 10 + (b & 0x0F)) for b in range(256)]

    def _decode_bcd_timestamp(self, data: bytes) -> str:
        """Decode BCD-encoded timestamp (Huawei format).

        Format: YYMMDDHHMMSS[timezone]
        Each byte is BCD (two decimal digits per byte).
        """
        try:
            bcd = self._BCD
            year = bcd[data[0]]
            month = bcd[data[1]]
            day = bcd[data[2]]
            hour = bcd[data[3]]
            minute = bcd[data[4]]
            second = bcd[data[5]]

            ts = f"20{year:02d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}"

            if len(data) > 6:
                tz_byte = data[6]
                if tz_byte == 0x2B or tz_byte == 0x2D:  # '+' or '-'
                    tz_char = chr(tz_byte)
                    if len(data) >= 9:
                        ts += f"{tz_char}{bcd[data[7]]:02d}:{bcd[data[8]]:02d}"
                    else:
                        ts += f"{tz_char}00:00"

            return ts
        except (ValueError, IndexError):
            return data.hex()

    def _parse_generic_ber(
        self,
        data: bytes,
        flatten: bool = True
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """Fallback generic BER parser without specific schema."""
        records = []
        all_columns = set()
        offset = 0
        record_num = 0

        while offset < len(data):
            try:
                tag, length, value, consumed = self._read_tlv(data, offset)

                if consumed == 0 or length == 0:
                    break

                # Create record from TLV
                fields = {
                    "__line_number__": record_num + 1,
                    "__record_type__": f"tag_{tag:02x}",
                    "tag": f"0x{tag:02X}",
                    "length": str(length),
                }

                # Decode nested content
                if tag & 0x20:  # Constructed type
                    nested = self._decode_nested_tlv(value, flatten)
                    fields.update(nested)
                else:
                    fields["value"] = self._decode_field_value(tag, value)

                all_columns.update(fields.keys())
                records.append(fields)

                offset += consumed
                record_num += 1

            except Exception as e:
                logger.debug(f"Generic BER parse error at {offset}: {e}")
                break

        return records, all_columns

    def _decode_nested_tlv(
        self,
        data: bytes,
        flatten: bool,
        prefix: str = "",
        depth: int = 0
    ) -> dict[str, Any]:
        """Recursively decode nested TLV structures."""
        if depth > 10 or len(data) < 2:
            return {}

        fields = {}
        offset = 0
        field_num = 0

        while offset < len(data) - 1:
            try:
                tag, length, value, consumed = self._read_tlv(data, offset)

                if consumed == 0 or length == 0:
                    break

                field_name = f"{prefix}field_{tag:02x}" if prefix else f"field_{tag:02x}"

                if tag & 0x20 and depth < 10:  # Constructed
                    nested = self._decode_nested_tlv(
                        value,
                        flatten,
                        f"{field_name}_" if flatten else "",
                        depth + 1
                    )
                    if flatten:
                        fields.update(nested)
                    else:
                        fields[field_name] = nested
                else:
                    fields[field_name] = self._decode_field_value(tag, value)

                offset += consumed
                field_num += 1

            except Exception:
                break

        return fields

    def _read_tlv(
        self,
        data: bytes,
        offset: int
    ) -> tuple[int, int, bytes, int]:
        """Read a single TLV (Tag-Length-Value) from BER data."""
        if offset >= len(data):
            return 0, 0, b"", 0

        start = offset

        # Read tag (1 or more bytes)
        tag = data[offset]
        offset += 1

        # Multi-byte tag
        if (tag & 0x1F) == 0x1F:
            while offset < len(data) and (data[offset] & 0x80):
                tag = (tag << 8) | data[offset]
                offset += 1
            if offset < len(data):
                tag = (tag << 8) | data[offset]
                offset += 1

        if offset >= len(data):
            return tag, 0, b"", offset - start

        # Read length
        length_byte = data[offset]
        offset += 1

        if length_byte < 0x80:
            length = length_byte
        elif length_byte == 0x80:
            # Indefinite length - find end-of-contents
            length = self._find_indefinite_length(data, offset)
        else:
            num_bytes = length_byte & 0x7F
            if num_bytes > 4:
                return tag, 0, b"", 0  # Invalid length encoding
            length = 0
            for _ in range(num_bytes):
                if offset >= len(data):
                    break
                length = (length << 8) | data[offset]
                offset += 1

        # Read value
        if offset + length > len(data):
            length = len(data) - offset

        value = data[offset:offset + length]
        consumed = offset + length - start

        return tag, length, value, consumed

    def _find_indefinite_length(self, data: bytes, start: int) -> int:
        """Find length of indefinite-length content (ends with 00 00)."""
        offset = start
        depth = 1
        while offset < len(data) - 1 and depth > 0:
            if data[offset] == 0x00 and data[offset + 1] == 0x00:
                depth -= 1
                if depth == 0:
                    return offset - start
            offset += 1
        return len(data) - start

    def _find_next_record(self, data: bytes, start: int) -> int:
        """Find the start of the next BER record."""
        # Look for common record start tags
        for i in range(start, min(start + 1000, len(data))):
            # Context-specific tags (0xA0-0xBF) or SEQUENCE (0x30)
            if data[i] == 0x30 or (0xA0 <= data[i] <= 0xBF):
                return i
        return -1

    def _flatten_dict(
        self,
        d: dict,
        parent_key: str = "",
        sep: str = "_"
    ) -> dict:
        """Flatten nested dictionary with underscore notation."""
        items = []
        for k, v in d.items():
            new_key = f"{parent_key}{sep}{k}" if parent_key else k
            if isinstance(v, dict):
                items.extend(self._flatten_dict(v, new_key, sep).items())
            elif isinstance(v, (list, tuple)):
                for i, item in enumerate(v):
                    if isinstance(item, dict):
                        items.extend(self._flatten_dict(item, f"{new_key}_{i}", sep).items())
                    else:
                        items.append((f"{new_key}_{i}", item))
            else:
                items.append((new_key, v))
        return dict(items)

    def _sanitize_column_name(self, name: str) -> str:
        """Sanitize column name for database."""
        # Replace special characters
        clean = name.replace(".", "_").replace("-", "_").replace(" ", "_")
        # Remove consecutive underscores
        while "__" in clean:
            clean = clean.replace("__", "_")
        # Remove leading/trailing underscores
        clean = clean.strip("_")
        return clean.lower() if clean else "field"

    def _value_to_string(self, value: Any) -> str:
        """Convert any value to string for database storage."""
        if value is None:
            return ""
        if isinstance(value, bytes):
            try:
                return value.decode("utf-8")
            except Exception:
                return value.hex()
        if isinstance(value, (list, tuple)):
            return ",".join(str(v) for v in value)
        if isinstance(value, dict):
            # Flatten small dicts, otherwise just stringify
            if len(value) <= 5:
                return ";".join(f"{k}={v}" for k, v in value.items())
            return str(value)
        return str(value)

    def get_priority(self) -> int:
        """ASN.1 parser has higher priority for .dat/.ber files."""
        return 5
