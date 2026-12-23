# Several callers at the same moment

Ten equal requests, two workers with the same message, a reader while a writer is busy: on AWS these run side by side. In a
test, threads stand for the Lambdas.

```python
def test_ten_equal_requests_make_one_order(mockkit):
    answers = mockkit.together(10, lambda n: mockkit.invoke(api.handler, order(key="k-1")))
    assert sorted(a.status for a in answers) == [200] * 9 + [201]
    assert len(mockkit.items("orders")) == 1
```

| Call | Does |
|---|---|
| `mockkit.together(10, fn)` | Calls `fn(0)` to `fn(9)`, each in its own thread, all from the same moment; returns their values in order |
| `mockkit.together(ship, read)` | Calls each function once |
| `mockkit.meet("dynamodb.GetItem", 2)` | The next two calls to it wait for each other, each with its answer ready |

While `together` runs, the threads take turns to make boto3 clients, because boto3's default session is not made for more
than one at a time. `together` raises the first error when all have ended, and names callers that still run after `timeout=30` seconds.

## Hold them at one point

Threads alone meet by luck, so a race would show now and then. `meet` makes it happen in every run. Both workers read `NEW`
before one of them writes:

```python
def test_two_workers_ship_once(mockkit):
    mockkit.meet("dynamodb.GetItem", 2)
    mockkit.together(2, lambda n: mockkit.invoke(worker.handler, message("o-1")))
    assert mockkit.items("orders") == [{"pk": "o-1", "status": "SHIPPED", "label": "L-1"}]
```

- It works for stubs, for moto and for web requests (`"POST /v1/labels"`). `match=` and `plain=` pick calls as in
  [`verify`](mockito.md#verify-how-often).
- A client that gives up and tries again makes a second call, so with a short client timeout one caller can meet itself.
- Only the next `count` calls wait. When fewer come within `timeout=5` seconds they go on, and the test fails and says how many
  came.
- It cannot hold a call made inside an event loop, because the others could never come. The test fails and says so.

## What is as on AWS, and what is not

| | |
|---|---|
| Conditional writes | One wins, as on [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/WorkingWithItems.html) and [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html). moto answers these two services one request at a time under mockkit; alone, it lets two threads both win now and then |
| Memory | Shared: a global of your module is the same in all threads. Lambdas do not share it |
| Environment | Shared: `AWS_LAMBDA_FUNCTION_NAME` names the function that started last. `context.function_name` is right in each |
| Roles | [Each function has its own](permissions.md#one-role-for-each-function) |
