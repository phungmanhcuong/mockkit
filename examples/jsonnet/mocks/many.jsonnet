// `count` invoices in pages of 50. Every fifth one is paid.
local lib = import 'invoices.libsonnet';

function(count=120) {
  aws: lib.pages([lib.invoice(n, if n % 5 == 0 then 'PAID' else 'OPEN') for n in std.range(1, count)], size=50),
}
