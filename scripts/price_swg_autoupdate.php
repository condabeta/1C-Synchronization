<?php
/**
 * price_swg_autoupdate.php
 * ------------------------------------------------------------------
 * Automatic SWG price update, direct to the live OpenCart site.
 *
 * SWG ships a YML feed: <offer><vendorCode> = site sku, <price>. SWG has NO markup
 * (site price = feed price as-is, rounded to whole rubles). This script fetches the
 * feed, matches by oc_product.sku, and updates oc_product.price for changed items.
 *
 * SAFETY: changes beyond MAX_RATIO (default 2×) are NOT applied automatically — they
 * are written to the review log so a feed glitch can never push a crazy price live.
 * Review them and apply by hand (see the client manual).
 *
 * Idempotent; safe to run on a cron. Run:
 *   php price_swg_autoupdate.php --dry-run   # report only
 *   php price_swg_autoupdate.php             # apply safe changes
 *
 * Setup (scripts/price_automation_setup.md):
 *   /root/price_automation/
 *     price_swg_autoupdate.php
 *     swg_url.txt        <- one line: the private SWG YML feed URL
 *   then a cron entry (staggered time).
 */

error_reporting(E_ALL & ~E_DEPRECATED & ~E_NOTICE);

$DRY       = in_array('--dry-run', $argv, true);
$SITE      = getenv('SITE_DIR')  ?: '/var/www/svetoyar/data/www/svetoyar.pro';
$URL_FILE  = getenv('SWG_URL_FILE') ?: __DIR__ . '/swg_url.txt';
$LOG       = getenv('SWG_LOG')   ?: __DIR__ . '/price_swg.log';
$REVIEW    = getenv('SWG_REVIEW') ?: __DIR__ . '/price_swg_review.csv';
$MARKUP    = 1.0;      // SWG: no markup
$MAX_RATIO = 2.0;      // changes above this are logged, not applied

function fail($m) { fwrite(STDERR, $m . "\n"); exit(1); }
function logline($f, $s) { @file_put_contents($f, $s, FILE_APPEND); }

if (!is_file($URL_FILE)) fail("feed URL file not found: $URL_FILE");
$url = trim(file_get_contents($URL_FILE));
if ($url === '') fail("feed URL file is empty: $URL_FILE");

if (!is_file($SITE . '/config.php')) fail("config.php not found at $SITE");
require $SITE . '/config.php';
$db = @new mysqli(DB_HOSTNAME, DB_USERNAME, DB_PASSWORD, DB_DATABASE, defined('DB_PORT') ? (int)DB_PORT : 3306);
if ($db->connect_errno) fail('DB connect failed: ' . $db->connect_error);
$db->set_charset('utf8mb4');

// --- fetch + parse the feed ---
$ctx = stream_context_create(['http' => ['timeout' => 180], 'https' => ['timeout' => 180]]);
$xmlRaw = @file_get_contents($url, false, $ctx);
if ($xmlRaw === false) fail("could not fetch SWG feed");
$xml = @simplexml_load_string($xmlRaw);
if ($xml === false) fail("could not parse SWG feed XML");

$feed = [];  // sku => price (rounded)
foreach ($xml->xpath('//offer') as $o) {
    $sku = trim((string)$o->vendorCode);
    if ($sku === '') $sku = trim((string)$o['id']);
    $price = (string)$o->price;
    if ($sku === '' || $price === '') continue;
    $p = round(floatval(str_replace([',', ' '], ['.', ''], $price)) * $MARKUP);
    if ($p > 0) $feed[$sku] = $p;
}
if (!$feed) fail("feed parsed but no offers found");

// --- current site prices for those skus ---
$skus = array_keys($feed);
$applied = 0; $held = 0; $scanned = 0;
$review_rows = [];
$upd = $db->prepare("UPDATE oc_product SET price=? WHERE product_id=? AND sku=?");

// backup of this run's changes (rolling: dropped+recreated each apply)
$changed_pids = [];
$changed = [];  // [product_id, sku, cur, new]

$in = "'" . implode("','", array_map([$db, 'real_escape_string'], $skus)) . "'";
$res = $db->query("SELECT product_id, sku, price FROM oc_product WHERE sku IN ($in)");
while ($row = $res->fetch_assoc()) {
    $scanned++;
    $sku = $row['sku'];
    if (!isset($feed[$sku])) continue;
    $cur = round(floatval($row['price']));
    $new = $feed[$sku];
    if ($cur == $new) continue;
    $lo = max(1, min($cur, $new)); $hi = max(1, $cur, $new);
    $ratio = $hi / $lo;
    if ($ratio > $MAX_RATIO) {
        $held++;
        $review_rows[] = sprintf("%s;%d;%d;%.1f\n", $sku, $cur, $new, $ratio);
        continue;
    }
    $changed[] = [$row['product_id'], $sku, $cur, $new];
    $changed_pids[] = (int)$row['product_id'];
}

if (!$DRY && $changed) {
    // rolling backup of what we are about to change
    $db->query("DROP TABLE IF EXISTS oc_product_price_bak_swg");
    $db->query("CREATE TABLE oc_product_price_bak_swg AS SELECT product_id, price FROM oc_product WHERE product_id IN (" . implode(',', $changed_pids) . ")");
    foreach ($changed as $c) {
        $upd->bind_param('iis', $c[3], $c[0], $c[1]);
        $upd->execute();
    }
    $applied = count($changed);
} elseif ($DRY) {
    $applied = count($changed);
}

// review log for the held big jumps
if ($review_rows) {
    @file_put_contents($REVIEW, "sku;current;new;ratio\n" . implode('', $review_rows));
}
$line = sprintf("[%s] %sfeed=%d matched=%d applied=%d held(>%gx)=%d\n",
    date('Y-m-d H:i:s'), $DRY ? 'DRY-RUN ' : '', count($feed), $scanned, $applied, $MAX_RATIO, $held);
logline($LOG, $line);
echo $line;
if ($held) echo "  held big jumps -> $REVIEW ($held rows)\n";
$db->close();
