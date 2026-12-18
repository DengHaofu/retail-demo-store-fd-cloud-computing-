"""通过商城接口和后端存储读写测试数据，供购物流程、共享状态和持久性检查使用。"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from html import unescape
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

from lib import metrics
from lib.kubernetes import Cluster

from . import require
from .runtime import DEFAULT_EXECUTOR, utc_now


@dataclass(frozen=True)
class ProbeTools:
    """探针所需的集群和受限回调。调用方负责证据路径、端口转发进程与锁的生命周期。"""

    cluster: Cluster
    namespace: str
    forward: Callable[..., AbstractContextManager[str]]
    save: Callable[[str, object], object]
    write_text: Callable[[str, str], object]
    check_lease: Callable[[], None]


HTTP_EXECUTOR = """const http=require('http');const x=JSON.parse(process.argv[1]);const r=http.request(x.url,{method:x.method,headers:x.headers,agent:false},s=>{let b='';s.on('data',c=>b+=c);s.on('end',()=>console.log(JSON.stringify({status:s.statusCode,body:b})));});r.on('error',e=>{console.error(e.message);process.exit(1)});r.setTimeout(20000,()=>r.destroy(new Error('timeout')));if(x.body)r.write(x.body);r.end();"""


def service_http(tools: ProbeTools, url: str, method: str = "GET", body=None, headers=None,
                 executor: str = DEFAULT_EXECUTOR):
    """从指定 Pod 或 Deployment 的就绪副本发出 HTTP 请求，默认使用 Checkout 服务的副本。"""
    if executor.startswith("deployment/"):
        candidates = [pod for pod in tools.cluster.workload_pods(
            "deployment", executor.split("/", 1)[1], namespace=tools.namespace)
            if not pod["metadata"].get("deletionTimestamp")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", []))]
        require(candidates, "No ready non-terminating HTTP executor")
        executor = "pod/" + candidates[0]["metadata"]["name"]
    data = json.dumps(body) if body is not None else None
    head = {"Content-Type": "application/json", **(headers or {})}
    if data is not None:
        head["Content-Length"] = str(len(data.encode()))
    if method.upper() not in ("GET", "HEAD"):
        tools.check_lease()
    result = json.loads(tools.cluster.exec(tools.namespace, executor, [
        "node", "-e", HTTP_EXECUTOR,
        json.dumps({"url": url, "method": method, "body": data, "headers": head}),
    ]))
    require(200 <= result["status"] < 300, f"HTTP {result['status']} from {url}: {result['body'][:200]}")
    try:
        return json.loads(result["body"])
    except json.JSONDecodeError:
        return result["body"]


def catalog_fingerprint(tools: ProbeTools) -> str:
    products = service_http(tools, "http://catalog/catalog/products?size=10000")
    return hashlib.sha256(json.dumps(products, sort_keys=True).encode()).hexdigest()


def dynamodb(tools: ProbeTools, action: str, body: dict):
    """为请求签名，通过端口转发访问 DynamoDB Local。"""
    with tools.forward("service/carts-dynamodb", 8000) as base:
        now = utc_now()
        date, stamp = now.strftime("%Y%m%d"), now.strftime("%Y%m%dT%H%M%SZ")
        host = base.split("://")[1]
        payload = json.dumps(body).encode()
        headers = {"content-type": "application/x-amz-json-1.0", "host": host,
                   "x-amz-date": stamp, "x-amz-target": "DynamoDB_20120810." + action}
        signed = ";".join(sorted(headers))
        canonical = "POST\n/\n\n" + "".join(k + ":" + headers[k] + "\n" for k in sorted(headers)) + "\n" + signed + "\n" + hashlib.sha256(payload).hexdigest()
        scope = date + "/us-east-1/dynamodb/aws4_request"
        value = "AWS4-HMAC-SHA256\n" + stamp + "\n" + scope + "\n" + hashlib.sha256(canonical.encode()).hexdigest()
        key = b"AWS4secret"
        for part in (date, "us-east-1", "dynamodb", "aws4_request"):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        headers["Authorization"] = "AWS4-HMAC-SHA256 Credential=key/" + scope + ", SignedHeaders=" + signed + ", Signature=" + hmac.new(key, value.encode(), hashlib.sha256).hexdigest()
        with build_opener(ProxyHandler({})).open(Request(base, data=payload, headers=headers), timeout=20) as response:
            return json.loads(response.read())


def dynamodb_table_name(tools: ProbeTools) -> str:
    config = tools.cluster.get("configmap", "carts", namespace=tools.namespace)["data"]
    require(config["RETAIL_CART_PERSISTENCE_DYNAMODB_CREATE_TABLE"] == "false",
            "Carts startup would delete shared data; managed table creation must be disabled")
    return config["RETAIL_CART_PERSISTENCE_DYNAMODB_TABLE_NAME"]


def ensure_dynamodb_table(tools: ProbeTools) -> dict:
    """仅在表不存在且仍持锁时建表，核对键、索引和可用状态后保存表信息。"""
    name = dynamodb_table_name(tools)
    try:
        result = dynamodb(tools, "DescribeTable", {"TableName": name})
    except HTTPError as error:
        body = error.read().decode()
        require("ResourceNotFoundException" in body, "DynamoDB table lookup failed: " + body)
        tools.check_lease()
        result = dynamodb(tools, "CreateTable", {
            "TableName": name,
            "KeySchema": [{"AttributeName": "id", "KeyType": "HASH"}],
            "AttributeDefinitions": [
                {"AttributeName": "id", "AttributeType": "S"},
                {"AttributeName": "customerId", "AttributeType": "S"},
            ],
            "ProvisionedThroughput": {"ReadCapacityUnits": 1, "WriteCapacityUnits": 1},
            "GlobalSecondaryIndexes": [{
                "IndexName": "idx_global_customerId",
                "KeySchema": [{"AttributeName": "customerId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
                "ProvisionedThroughput": {"ReadCapacityUnits": 1, "WriteCapacityUnits": 1},
            }],
        })
    table = result.get("Table", result.get("TableDescription", {}))
    require(table.get("KeySchema") == [{"AttributeName": "id", "KeyType": "HASH"}], "Unexpected cart primary key")
    require(any(index["IndexName"] == "idx_global_customerId" for index in table.get("GlobalSecondaryIndexes", [])),
            "Cart customer index missing")
    tools.cluster.wait_for("DynamoDB table ACTIVE",
                         lambda: dynamodb(tools, "DescribeTable", {"TableName": name})["Table"]["TableStatus"] == "ACTIVE",
                         timeout=45)
    report = {"name": name, "managedBy": "T01; create only when missing, never delete on service startup"}
    tools.save("dynamodb-table", report)
    return report


def order_ids(tools: ProbeTools) -> set[str]:
    text = tools.cluster.exec(tools.namespace, "statefulset/orders-postgresql", [
        "psql", "-U", "orders", "-d", "orders", "-At", "-c",
        "SELECT coalesce(json_agg(id), '[]'::json) FROM orders;",
    ])
    return set(json.loads(text.strip()))


def data_counts(tools: ProbeTools) -> dict[str, int]:
    """统计订单数、购物车条目数和结算缓存键数，供恢复前后比对。"""
    count = 0
    body = {"TableName": dynamodb_table_name(tools), "Select": "COUNT", "ConsistentRead": True}
    while True:
        result = dynamodb(tools, "Scan", body)
        count += result["Count"]
        if not result.get("LastEvaluatedKey"):
            break
        body["ExclusiveStartKey"] = result["LastEvaluatedKey"]
    redis = tools.cluster.exec(tools.namespace, "deployment/checkout-redis", ["redis-cli", "DBSIZE"])
    return {"orders": len(order_ids(tools)), "cartItems": count, "checkoutKeys": int(redis.strip())}


def seed(tools: ProbeTools) -> dict:
    """为测试用户写入购物车和结算数据，返回快照供后续核对。"""
    customer = "t01-" + uuid4().hex
    product = service_http(tools, "http://catalog/catalog/products")[0]
    service_http(tools, f"http://carts/carts/{customer}/items", "POST",
                 {"itemId": product["id"], "quantity": 1, "unitPrice": int(product["price"])})
    item = {"id": product["id"], "name": product["name"], "quantity": 1, "price": int(product["price"])}
    address = {"firstName": "Course", "lastName": "Acceptance", "address1": "100 Main Street",
               "city": "Anytown", "state": "CA", "zip": "11111", "email": "t01@example.com"}
    checkout = service_http(tools, f"http://checkout/checkout/{customer}/update", "POST",
                            {"items": [item], "shippingAddress": address})
    cart = service_http(tools, f"http://carts/carts/{customer}/items")
    require(cart and cart[0]["itemId"] == product["id"], "Cart seed failed")
    return {"customer": customer, "cart": cart, "checkout": checkout, "product": product}


def assert_seed(tools: ProbeTools, fixture: dict) -> None:
    customer = fixture["customer"]
    require(service_http(tools, f"http://carts/carts/{customer}/items") == fixture["cart"],
            "Shared cart data changed")
    require(service_http(tools, f"http://checkout/checkout/{customer}") == fixture["checkout"],
            "Shared checkout data changed")


def metrics_count(tools: ProbeTools, pod: dict, service: str) -> tuple[float, str]:
    """返回单 Pod 上目标业务请求的累计计数与完整指标文本，供验收比较两次采样。"""
    path = metrics.metrics_path(service)
    text = service_http(tools, f"http://{pod['status']['podIP']}:8080{path}")
    counters = metrics.select(metrics.parse_text(text), metrics.request_counter_name(service))
    if not counters:
        raise metrics.MetricsError(f"no request counter series for {service}")

    # 新副本在 burst 前可能只有健康检查计数，尚未收到目标路由的请求。
    target = "/catalog/products" if service == "catalog" else "/carts/{customerId}/items"
    count = 0.0
    for sample in counters:
        if metrics.request_route(sample, service) != target:
            continue
        labels = sample["labels"]
        assert isinstance(labels, Mapping)
        # 仅兼容只带 path、不带 method 的旧 Catalog 样本。
        legacy = (service == "catalog" and "path" in labels
                  and not {"route", "url", "uri", "method"}.intersection(labels))
        if labels.get("method") == "GET" or legacy:
            count += float(sample["value"])
    return count, text


def burst(tools: ProbeTools, url: str, count: int = 100) -> dict:
    require(type(count) is int and count > 0, "burst count must be a positive integer")
    script = """
    const http = require('http'), count = Number(process.argv[2]);
    let issued = 0, ok = 0, errors = 0;
    function next() {
      if (issued >= count) return;
      issued++;
      function done(success) {
        if (success) ok++; else errors++;
        if (ok + errors === count) console.log(JSON.stringify({ok, errors}));
        else next();
      }
      http.get(process.argv[1], {agent:false}, response => {
        response.resume();
        response.on('end', () => done(response.statusCode === 200));
      }).on('error', () => done(false));
    }
    for (let i = 0; i < Math.min(8, count); i++) next();
    """
    result = json.loads(tools.cluster.exec(tools.namespace, DEFAULT_EXECUTOR, ["node", "-e", script, url, str(count)]))
    require(result["ok"] == count and result["errors"] == 0, "Service burst had failures")
    return result


def smoke(tools: ProbeTools) -> dict:
    """通过商城 UI 完成一次购物，检查确认页上的订单号是否与 PostgreSQL 中新增的订单一致。"""
    before = order_ids(tools)
    jar = CookieJar()
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(jar))
    steps: list[dict] = []

    with tools.forward() as base:
        def request(path: str, form=None):
            data = urlencode(form).encode() if form is not None else None
            if data is not None:
                tools.check_lease()
            with opener.open(Request(base + path, data=data), timeout=45) as response:
                body = response.read().decode()
                steps.append({"path": path, "method": "POST" if form is not None else "GET",
                              "status": response.status, "bytes": len(body)})
                tools.save("http-steps", steps)
                return body

        request("/home")
        products = json.loads(request("/proxy/catalog/products"))
        require(products and products[0]["id"], "Catalog returned no product")
        product = products[0]
        request("/catalog/" + product["id"])
        request("/cart", {"productId": product["id"], "quantity": 1})
        cart = request("/cart")
        require(product["name"] in unescape(cart), "Added product missing from cart page")
        request("/checkout")
        shipping = request("/checkout", {"firstName": "Course", "lastName": "Smoke",
                                         "email": "course-smoke@example.com", "address1": "100 Main Street",
                                         "address2": "", "city": "Anytown", "state": "CA", "zipCode": "11111"})
        tokens = re.findall(r'<input[^>]*name="(?:token|delivery-[^"]+)"[^>]*value="([^"]+)"', shipping)
        if not tokens:
            tokens = re.findall(r'<input[^>]*value="([^"]+)"[^>]*name="(?:token|delivery-[^"]+)"', shipping)
        tools.write_text("checkout-delivery.html", shipping)
        require(tokens, "No delivery option on checkout page")
        request("/checkout/delivery", {"token": tokens[0]})
        confirmation = request("/checkout/payment", {"cardHolder": "Course Smoke",
                                                     "cardNumber": "1234567890123456",
                                                     "expiryDate": "01/35", "cvc": "123"})
    after = order_ids(tools)
    created = after - before
    require(len(created) == 1 and next(iter(created)) in confirmation,
            "UI confirmation must match a new PostgreSQL order")
    require(product["name"] in unescape(confirmation), "Ordered product missing from confirmation page")
    return {"passed": True, "productId": product["id"], "createdOrderId": next(iter(created)),
            "postgresOrderCountBefore": len(before), "postgresOrderCountAfter": len(after),
            "sessionCount": len([cookie for cookie in jar if cookie.name == "SESSIONID"]),
            "steps": steps,
            "scope": "One UI shopping flow through Service endpoints with PostgreSQL order verification. "
                     "Payment/shipping are simulated. Not a load or scaling experiment."}
