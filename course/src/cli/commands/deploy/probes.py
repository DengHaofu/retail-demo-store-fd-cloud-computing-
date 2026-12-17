"""商城应用层探针：真实 Service 调用、DynamoDB、订单与数据计数。"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from html import unescape
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

from . import DeployContext, require, utc

HTTP_EXECUTOR = """const http=require('http');const x=JSON.parse(process.argv[1]);const r=http.request(x.url,{method:x.method,headers:x.headers,agent:false},s=>{let b='';s.on('data',c=>b+=c);s.on('end',()=>console.log(JSON.stringify({status:s.statusCode,body:b})));});r.on('error',e=>{console.error(e.message);process.exit(1)});r.setTimeout(20000,()=>r.destroy(new Error('timeout')));if(x.body)r.write(x.body);r.end();"""


def service_http(env: DeployContext, url: str, method: str = "GET", body=None, headers=None,
                 executor: str = "deployment/checkout"):
    """从固定 Checkout Pod 经 Service 名称发起真实请求；定向 Pod 读取只用于共享状态核验。"""
    if executor.startswith("deployment/"):
        candidates = [pod for pod in env.cluster.workload_pods(
            "deployment", executor.split("/", 1)[1], namespace=env.namespace)
            if not pod["metadata"].get("deletionTimestamp")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", []))]
        require(candidates, "No ready non-terminating HTTP executor")
        executor = "pod/" + candidates[0]["metadata"]["name"]
    data = json.dumps(body) if body is not None else None
    head = {"Content-Type": "application/json", **(headers or {})}
    if data is not None:
        head["Content-Length"] = str(len(data.encode()))
    result = json.loads(env.cluster.exec(env.namespace, executor, [
        "node", "-e", HTTP_EXECUTOR,
        json.dumps({"url": url, "method": method, "body": data, "headers": head}),
    ]))
    require(200 <= result["status"] < 300, f"HTTP {result['status']} from {url}: {result['body'][:200]}")
    try:
        return json.loads(result["body"])
    except json.JSONDecodeError:
        return result["body"]


def catalog_fingerprint(env: DeployContext) -> str:
    products = service_http(env, "http://catalog/catalog/products?size=10000")
    return hashlib.sha256(json.dumps(products, sort_keys=True).encode()).hexdigest()


def dynamodb(env: DeployContext, action: str, body: dict):
    """经 UI 端口转发读取 DynamoDB Local；签名与表名由平台维护。"""
    with env.forward("service/carts-dynamodb", 8000) as base:
        now = utc()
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


def dynamodb_table_name(env: DeployContext) -> str:
    config = env.cluster.get("configmap", "carts", namespace=env.namespace)["data"]
    require(config["RETAIL_CART_PERSISTENCE_DYNAMODB_CREATE_TABLE"] == "false",
            "Carts startup would delete shared data; managed table creation must be disabled")
    return config["RETAIL_CART_PERSISTENCE_DYNAMODB_TABLE_NAME"]


def ensure_dynamodb_table(env: DeployContext) -> dict:
    name = dynamodb_table_name(env)
    try:
        result = dynamodb(env, "DescribeTable", {"TableName": name})
    except HTTPError as error:
        body = error.read().decode()
        require("ResourceNotFoundException" in body, "DynamoDB table lookup failed: " + body)
        result = dynamodb(env, "CreateTable", {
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
    env.cluster.wait_for("DynamoDB table ACTIVE",
                         lambda: dynamodb(env, "DescribeTable", {"TableName": name})["Table"]["TableStatus"] == "ACTIVE",
                         timeout=45)
    return env.save("dynamodb-table", {"name": name, "managedBy": "T01; create only when missing, never delete on service startup"})


def order_ids(env: DeployContext) -> set[str]:
    text = env.cluster.exec(env.namespace, "statefulset/orders-postgresql", [
        "psql", "-U", "orders", "-d", "orders", "-At", "-c",
        "SELECT coalesce(json_agg(id), '[]'::json) FROM orders;",
    ])
    return set(json.loads(text.strip()))


def data_counts(env: DeployContext) -> dict[str, int]:
    count = 0
    body = {"TableName": dynamodb_table_name(env), "Select": "COUNT", "ConsistentRead": True}
    while True:
        result = dynamodb(env, "Scan", body)
        count += result["Count"]
        if not result.get("LastEvaluatedKey"):
            break
        body["ExclusiveStartKey"] = result["LastEvaluatedKey"]
    redis = env.cluster.exec(env.namespace, "deployment/checkout-redis", ["redis-cli", "DBSIZE"])
    return {"orders": len(order_ids(env)), "cartItems": count, "checkoutKeys": int(redis.strip())}


def seed(env: DeployContext) -> dict:
    """种入一组跨副本共享状态 fixture；返回可重复比对的快照。"""
    customer = "t01-" + uuid4().hex
    product = service_http(env, "http://catalog/catalog/products")[0]
    service_http(env, f"http://carts/carts/{customer}/items", "POST",
                 {"itemId": product["id"], "quantity": 1, "unitPrice": int(product["price"])})
    item = {"id": product["id"], "name": product["name"], "quantity": 1, "price": int(product["price"])}
    address = {"firstName": "Course", "lastName": "Acceptance", "address1": "100 Main Street",
               "city": "Anytown", "state": "CA", "zip": "11111", "email": "t01@example.com"}
    checkout = service_http(env, f"http://checkout/checkout/{customer}/update", "POST",
                            {"items": [item], "shippingAddress": address})
    cart = service_http(env, f"http://carts/carts/{customer}/items")
    require(cart and cart[0]["itemId"] == product["id"], "Cart seed failed")
    return {"customer": customer, "cart": cart, "checkout": checkout, "product": product}


def assert_seed(env: DeployContext, fixture: dict) -> None:
    customer = fixture["customer"]
    require(service_http(env, f"http://carts/carts/{customer}/items") == fixture["cart"],
            "Shared cart data changed")
    require(service_http(env, f"http://checkout/checkout/{customer}") == fixture["checkout"],
            "Shared checkout data changed")


def metrics_count(env: DeployContext, pod: dict, service: str) -> tuple[float, str]:
    path = "/metrics" if service == "catalog" else "/actuator/prometheus"
    text = service_http(env, f"http://{pod['status']['podIP']}:8080{path}")
    matches = []
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        if service == "catalog":
            selected = line.startswith("gin_requests_total{") and "/catalog/products" in line
        else:
            selected = (line.startswith("http_server_requests_seconds_count{")
                        and "/carts/{customerId}/items" in line and 'method="GET"' in line)
        if selected:
            matches.append(float(line.split()[-1]))
    return sum(matches), text


def burst(env: DeployContext, url: str, count: int = 100) -> dict:
    script = ("const h=require('http');let n=0,ok=0,errors=0;function next(){if(n++>=100){if(ok+errors===100)"
              "console.log(JSON.stringify({ok,errors}));return}h.get(process.argv[1],{agent:false},r=>{r.resume();"
              "r.on('end',()=>{if(r.statusCode===200)ok++;else errors++;next()})}).on('error',()=>{errors++;next()})}"
              "for(let i=0;i<8;i++)next();")
    result = json.loads(env.cluster.exec(env.namespace, "deployment/checkout", ["node", "-e", script, url]))
    require(result["ok"] == count and result["errors"] == 0, "Service burst had failures")
    return result


def smoke(env: DeployContext) -> dict:
    """一次 UI 购物流程，核对 PostgreSQL 订单确实新增。"""
    before = order_ids(env)
    jar = CookieJar()
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(jar))
    steps: list[dict] = []

    with env.forward() as base:
        def request(path: str, form=None):
            data = urlencode(form).encode() if form is not None else None
            with opener.open(Request(base + path, data=data), timeout=45) as response:
                body = response.read().decode()
                steps.append({"path": path, "method": "POST" if form is not None else "GET",
                              "status": response.status, "bytes": len(body)})
                env.save("http-steps", steps)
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
        env.write_text("checkout-delivery.html", shipping)
        require(tokens, "No delivery option on checkout page")
        request("/checkout/delivery", {"token": tokens[0]})
        confirmation = request("/checkout/payment", {"cardHolder": "Course Smoke",
                                                     "cardNumber": "1234567890123456",
                                                     "expiryDate": "01/35", "cvc": "123"})
    after = order_ids(env)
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
