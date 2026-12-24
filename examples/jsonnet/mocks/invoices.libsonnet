// What the mock files of this folder share: small functions with good defaults.
{
  invoice(n, status='OPEN', cents=1000):: {
    customer: 'ann',
    id: 'i-%03d' % n,
    status: status,
    cents: cents,
  },

  // One answer to Query for each page. Every page but the last names its last item, and the next call starts there.
  pages(items, size):: [
    local last = std.length(items) - 1;
    local key(n) = { customer: items[n].customer, id: items[n].id };
    local to = std.min(from + size - 1, last);
    {
      service: 'dynamodb',
      operation: 'Query',
      plain: true,
      match: { ExclusiveStartKey: if from == 0 then { '$exists': false } else key(from - 1) },
      response: {
        Items: items[from:to + 1],
        [if to < last then 'LastEvaluatedKey']: key(to),
      },
    }
    for from in std.range(0, std.length(items) - 1)
    if from % size == 0
  ],
}
