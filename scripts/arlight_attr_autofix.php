<?php
/**
 * arlight_attr_autofix.php
 * ------------------------------------------------------------------
 * Keeps Arlight «Технические характеристики» on the live site correct.
 *
 * The site renders specs from oc_product_description.attr (an HTML string of
 * "Название: значение ; …" pairs). Arlight's characteristic import writes the raw
 * CODE for enumerated/colour parameters (e.g. "Цвет покрытия: #ffffff",
 * "Тип управления: 17") and leaves empty ranges ("Ток нагрузки: .. A"). This
 * script rewrites each attr with the proper LABEL from Arlight's parameters.xml
 * (keyed by parameter name + code) and drops empty ranges.
 *
 * It is IDEMPOTENT: decoding an already-decoded value changes nothing, so it is
 * safe to run on a schedule. Run it nightly (cron) so codes never linger after an
 * Arlight import.
 *
 * Usage:
 *   php arlight_attr_autofix.php --dry-run    # report only, change nothing
 *   php arlight_attr_autofix.php              # apply
 *
 * Setup (see scripts/arlight_autofix_setup.md):
 *   - place this file and a current parameters.xml together in a non-web dir
 *     (e.g. /root/arlight_autofix/), then add a cron entry.
 *
 * Config via env or the constants below.
 */

error_reporting(E_ALL & ~E_DEPRECATED & ~E_NOTICE);

$DRY      = in_array('--dry-run', $argv, true);
$SITE     = getenv('SITE_DIR')   ?: '/var/www/svetoyar/data/www/svetoyar.pro';
$PARAMS   = getenv('PARAMS_XML') ?: __DIR__ . '/parameters.xml';
$LOG      = getenv('AUTOFIX_LOG') ?: __DIR__ . '/arlight_attr_autofix.log';

function fail($msg) {
    fwrite(STDERR, $msg . "\n");
    exit(1);
}

/* ---- DB credentials from OpenCart config ---- */
if (!is_file($SITE . '/config.php')) fail("config.php not found at $SITE");
require $SITE . '/config.php';
$port = defined('DB_PORT') ? (int)DB_PORT : 3306;
$db = @new mysqli(DB_HOSTNAME, DB_USERNAME, DB_PASSWORD, DB_DATABASE, $port);
if ($db->connect_errno) fail('DB connect failed: ' . $db->connect_error);
$db->set_charset('utf8mb4');

/* ---- decode map: name(lower) => [ code => label ] from parameters.xml ---- */
if (!is_file($PARAMS)) fail("parameters.xml not found at $PARAMS");
$xml = @simplexml_load_file($PARAMS);
if ($xml === false) fail("could not parse $PARAMS");

$pmap = [];
foreach ($xml->xpath('//parameter') as $p) {
    $name = trim((string)$p->name);
    if ($name === '') continue;
    $key = mb_strtolower($name, 'UTF-8');
    if (!isset($pmap[$key])) $pmap[$key] = [];
    if (isset($p->select)) {
        foreach ($p->select->option as $o) {
            $code  = trim((string)$o['value']);
            $label = trim((string)$o);
            if ($code !== '') $pmap[$key][$code] = $label;
        }
    }
}

/**
 * Rewrite one attr string. $changed is set true when anything was decoded/dropped.
 */
function fix_attr($attr, $pmap, &$changed) {
    $changed = false;
    $body = preg_replace('/(&lt;br&gt;|<br\s*\/?>)/iu', '', $attr);
    $out = [];
    foreach (explode(';', $body) as $part) {
        $part = trim($part);
        if ($part === '') continue;
        if (strpos($part, ':') === false) { $out[] = $part; continue; }
        list($name, $val) = explode(':', $part, 2);
        $name = trim($name);
        $val  = trim($val);
        if (mb_strpos($name, '(прайс)') !== false) { $out[] = "$name: $val"; continue; }
        if (preg_match('/^\.\.\s*[^\d]*$/u', $val)) { $changed = true; continue; } // empty range -> drop
        $key = mb_strtolower($name, 'UTF-8');
        if (isset($pmap[$key][$val]) && $pmap[$key][$val] !== $val) {
            $val = $pmap[$key][$val];
            $changed = true;
        }
        $out[] = "$name: $val";
    }
    return implode(' ; ', $out);
}

/* ---- scan and apply ---- */
$res = $db->query("SELECT product_id, language_id, attr FROM oc_product_description WHERE attr IS NOT NULL AND attr <> ''");
if (!$res) fail('query failed: ' . $db->error);

$upd = $db->prepare("UPDATE oc_product_description SET attr=? WHERE product_id=? AND language_id=?");
$scanned = 0; $fixed = 0;
while ($row = $res->fetch_assoc()) {
    $scanned++;
    $new = fix_attr($row['attr'], $pmap, $changed);
    if ($changed && $new !== $row['attr']) {
        $fixed++;
        if (!$DRY) {
            $upd->bind_param('sii', $new, $row['product_id'], $row['language_id']);
            $upd->execute();
        }
    }
}

$line = sprintf("[%s] %sparams=%d scanned=%d fixed=%d\n",
    date('Y-m-d H:i:s'), $DRY ? 'DRY-RUN ' : '', count($pmap), $scanned, $fixed);
@file_put_contents($LOG, $line, FILE_APPEND);
echo $line;
$db->close();
