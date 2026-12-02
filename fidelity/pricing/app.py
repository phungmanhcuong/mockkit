def handler(event, context):
    if event.get("fail"):
        raise KeyError("tax table missing")
    return {"total_cents": 1250, "tax_cents": 100}
