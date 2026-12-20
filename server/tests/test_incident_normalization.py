"""Regression tests for incident title masking and the Drain partition key."""
import pytest

from tracedown_server.incidents.normalization import classify, normalize, semantic_key


def test_legacy_placeholders():
    text = """  refund('Alice', "order 101") failed at deadbeef after 3.25 s on try 2  """
    assert normalize(text) == "refund(<v>, <v>) failed at <id> after <n> s on try <n>"
    assert semantic_key(text) == ()
    assert normalize(" ") == ""


def test_status_and_order_numbers_are_different_kinds_of_evidence():
    first = "charge() failed: HTTP 403 for order 500 after 429 ms"
    same = "charge() failed: HTTP 403 for order 401 after 503 ms"
    other = "charge() failed: HTTP 500 for order 403 after 429 ms"
    assert normalize(first) == normalize(same) == "charge() failed: HTTP 403 for order <n> after <n> ms"
    assert semantic_key(first) == semantic_key(same) == ("http:403",)
    assert normalize(first) != normalize(other)
    assert semantic_key(other) == ("http:500",)
    assert semantic_key("error_code=403") == ("code:403",)


@pytest.mark.parametrize("text", [
    "HTTP/1.1 403 Forbidden", "HTTP status code: 403", "http.status_code=403",
    """{"statusCode":"403"}""", "status='403'", "'HTTP 403'", "403 Client Error: Forbidden",
    "服务返回HTTP状态码为403", "响应码：403", "状态码是“403”",
    "HTTP 错误码：403", "HTTP返回【403】", "响应状态码＝403", "ERROR: STATUS_CODE=403",
    "错误：HTTP403", "request: HTTP returned 403",
])
def test_http_spellings(text):
    assert semantic_key(text) == ("http:403",)
    assert "403" in normalize(text)


@pytest.mark.parametrize("text, code", [
    ("error_code=1207", "1207"), ("errCode: '1208'", "1208"),
    ("carrier returned code 'ADDR-17' for 'South Ferry'", "ADDR-17"),
    ('{"error":{"code":"payment_declined"}}', "PAYMENT_DECLINED"),
    ("{'bizCode': 'PAY_001'}", "PAY_001"), ("business error code is -101", "-101"),
    ("订单号A909业务错误码是“PAY_401”", "PAY_401"), ("错误代码：-1001", "-1001"),
    ("业务码='0012'", "0012"), ("SQLSTATE 23505", "23505"), ("SQLSTATE[42P01]", "42P01"),
    ("with reason EXPIRED", "EXPIRED"), ("错误码PAY_013", "PAY_013"), ("errno=28", "28"),
    ("'ERR_OUT_OF_STOCK'", "ERR_OUT_OF_STOCK"), ("failed: E1001", "E1001"),
    ("业务错误码：【PAY_401】", "PAY_401"), ("err：－1207", "-1207"),
    ("失败（ERR_NO_STOCK），请重试", "ERR_NO_STOCK"), ("失败E1234，稍后重试", "E1234"),
    ("ERROR: SQLSTATE[42P06]", "42P06"), ("数据库sql_state：‘42p06’", "42P06"),
    ('{"sqlState":"3D000"}', "3D000"), ("SQL State = 0A000", "0A000"),
    ("ERROR: SQL_STATE[42P06]", "42P06"), ("“code”：“ORDER_NOT_FOUND”", "ORDER_NOT_FOUND"),
])
def test_business_code_spellings(text, code):
    assert semantic_key(text) == (f"code:{code}",)
    assert code in normalize(text)


def test_errno_is_preserved_in_prose_and_quoted_messages():
    assert classify("写入失败ENOSPC，重试2次") == ("写入失败code=ENOSPC，重试<n>次", ("code:ENOSPC",))
    assert classify('"read ECONNRESET from client"') == ("code=ECONNRESET", ("code:ECONNRESET",))
    assert semantic_key("errno=econnreset，DNS EAI_AGAIN") == ("code:EAI_AGAIN", "code:ECONNRESET")
    assert semantic_key("TimeoutError: ETIMEDOUT, errno=ETIMEDOUT") == (
        "code:ETIMEDOUT", "exception:TimeoutError",
    )


@pytest.mark.parametrize("name", [
    "ValueError", "KeyError", "NullPointerException", "PoolTimeout", "ReadTimeout",
])
def test_exception_leaf_is_preserved_even_in_a_quoted_message(name):
    text = f"""Unhandled 'package.{name}: email=alice@example.com' in "march.csv" """
    assert semantic_key(text) == (f"exception:{name}",)
    assert normalize(text) == f"Unhandled {name} in <v>"


def test_key_is_independent_of_field_order_and_duplicates():
    text = """{"status": 500, "errorCode": "BIZ_31", "exception.type": "ValueError"}"""
    other = "ValueError: HTTP 500 (error_code=biz_31), status=500"
    assert semantic_key(text) == semantic_key(other) == ("code:BIZ_31", "exception:ValueError", "http:500")
    assert semantic_key("HTTPError: 403 Forbidden") == ("exception:HTTPError", "http:403")
    assert semantic_key("HTTPError：403") == ("exception:HTTPError", "http:403")
    assert semantic_key("HTTP 429 then HTTP 503") == ("http:429", "http:503")


def test_mask_a_whole_reference_or_timestamp_regardless_of_format():
    first = "Order ORD-N7PS2J at 2025-04-09T22:01:09Z, req_X8wda4Br, 350c1a3d-0b03-4fd5-ad21-8f04ab793321"
    other = "Order ORD-378640 at 2025-04-11T15:02:38.831+02:00, req_05tNWL2j, 13017F98-3519-45AD-805B-22D31BCA6BB9"
    assert normalize(first) == normalize(other) == "Order <id> at <n>, <id>, <id>"
    assert semantic_key(first) == semantic_key(other) == ()
    assert normalize("订单号：A123失败") == normalize("订单号：B567失败") == "订单号：<id>失败"


@pytest.mark.parametrize("text", [
    "Basket 403 missing", "HTTP 4030", "http 500.25", "status=600", "status_code=404x",
    "user_status=500", "order_code=1207", "status code 1234", "postal code '9410'",
    "verification code: 123456", "order #E1234", "code expired", "response time 500 ms",
    """{"order_id":"E1234","token":"ERR_PRIVATE","password":"HiddenError"}""",
    "ERROR: POST /orders, EMPTY QUEUE", "SQLSTATE ERROR", "SQLSTATE=1234", "schema 42P06",
    "请求ID：E1234，令牌=ERR_PRIVATE，密码：ENOSPC", "request: E1234 req_id=E1234 token=[ECONNRESET]",
    "订单号【E1234】，版本E1234", "code=ORD-123456", "code=v2", "error: 500 ms",
    "金额 1,234.50 元，查询返回 503 条记录，版本 4.2.9",
    "错误：1,234.50 元", "HTTP 返回 500 条记录", "errno=ERROR",
    "token=SQLSTATE[42P06] password=HTTP403 Authorization: Bearer ERR_PRIVATE",
])
def test_do_not_promote_unrelated_values_to_identifiers(text):
    assert semantic_key(text) == ()


def test_quoted_payload_is_not_copied_into_a_signature():
    text = r'''can't post 'Alice\'s order' (token="ERR_PRIVATE") "HTTP 403: a@example.com"'''
    assert normalize(text) == "can't post <v> (token=<v>) HTTP 403"
    assert semantic_key(text) == ("http:403",)
    for value in ["1234 private", "deadbeef", "sk_live_abc123", "alice@example.com", "someone-private",
                  "350c1a3d-0b03-4fd5-ad21-8f04ab793321", "1744236069000", "A" * 200]:
        assert normalize(f'code="{value}"') == "code=<v>"
        assert semantic_key(f'code="{value}"') == ()


def test_json_embedded_in_a_quoted_message_keeps_only_the_error_code():
    text = r'''"failed {\"error_code\": \"1208\", \"access_token\": \"ERR_PRIVATE\", \"order_id\": \"E1234\"}"'''
    assert normalize(text) == "code=1208"
    assert semantic_key(text) == ("code:1208",)


def test_unclosed_quotes_and_long_nonmatching_fields_do_not_hide_a_later_status():
    text = 'code' + ' ' * 20_000 + '!' + '“' * 10_000 + ' HTTP 429'
    assert semantic_key(text) == ("http:429",)


def test_status_needs_http_context_and_namespaced_code_needs_failure_context():
    assert semantic_key("PUT /cache/13 返回503，稍后重试") == ("http:503",)
    assert semantic_key("POST /login responded with 401") == ("http:401",)
    assert semantic_key("查询返回 401 条记录") == ()
    assert semantic_key("lookup returned 403 rows") == ()
    assert semantic_key("rejected [INV-1207]") == semantic_key("返回 INV-1207") == ("code:INV-1207",)
    assert semantic_key("order [INV-1207] failed") == semantic_key("failed [ORD-1207]") == ()
    assert normalize("REF-20251023-8080 rejected") == "<id> rejected"


@pytest.mark.parametrize("text", [
    "AGT-320: task failed", "operation failed (AGT-320)", "进程退出【AGT-320】", "同步失败（AGT-320）",
])
def test_machine_code_positions(text):
    assert semantic_key(text) == ("code:AGT-320",)


@pytest.mark.parametrize("text", [
    "order (AGT-320)", "ticket [USR-320]", "account [ID-281]", "用户（USR-102）",
    "job [23503] insert failed", "batch (23505)", "items (403)", "version 4.2.1", "REQ-321: reset",
])
def test_protocol_like_references_are_not_evidence(text):
    assert semantic_key(text) == ()


def test_protocol_positions_preserve_detailed_status():
    assert semantic_key("GET reports/old returned 403") == ("http:403",)
    assert semantic_key("请求被拒绝（403）") == ("http:403",)
    assert semantic_key("mail rejected (550 5.7.1)") == ("smtp:550 5.7.1",)
    assert semantic_key("数据库插入失败 (23503)") == ("code:23503",)
