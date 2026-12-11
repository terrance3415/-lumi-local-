import ast
from pathlib import Path


def test_payment_api_routes_are_syntax_valid_and_test_mode_gated():
    source = Path("app.py").read_text()
    tree = ast.parse(source)
    routes = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Call) and decorator.args:
                    route = decorator.args[0]
                    if isinstance(route, ast.Constant):
                        routes[route.value] = node.name

    assert routes["/api/payments/config"] == "payment_config"
    assert routes["/api/payments/checkout"] == "create_payment_checkout"
    assert routes["/api/payments/status/{session_id}"] == "payment_status"
    checkout = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "create_payment_checkout")
    checkout_source = ast.get_source_segment(source, checkout)
    assert 'body.get("confirm") is not True' in checkout_source
    assert 'startswith("sk_test_")' in checkout_source
    assert "PaymentApproval(" in checkout_source
