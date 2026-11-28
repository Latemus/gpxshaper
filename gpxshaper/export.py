"""GPX and HTML (Leaflet) export."""
import json
from pathlib import Path
from xml.sax.saxutils import escape


def route_latlon(G, c):
    return [(G.nodes[n]["lat"], G.nodes[n]["lon"]) for n in c.nodes]


def template_latlon(proj, c):
    lat, lon = proj.to_latlon(c.template_xy[:, 0], c.template_xy[:, 1])
    pts = list(zip(lat.tolist(), lon.tolist()))
    return pts + pts[:1]


def write_gpx(path: Path, name: str, latlon):
    pts = "\n".join(f'      <trkpt lat="{la:.7f}" lon="{lo:.7f}"/>' for la, lo in latlon)
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="gpxshaper" '
        'xmlns="http://www.topografix.com/GPX/1/1">\n'
        f'  <trk>\n    <name>{escape(name)}</name>\n    <trkseg>\n{pts}\n'
        '    </trkseg>\n  </trk>\n</gpx>\n',
        encoding="utf-8",
    )


HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>__TITLE__</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  html,body{margin:0;height:100%;font:14px/1.4 system-ui,sans-serif}
  #map{position:absolute;inset:0 340px 0 0}
  #side{position:absolute;top:0;right:0;bottom:0;width:340px;overflow:auto;
        padding:14px;box-sizing:border-box;background:#fafafa;border-left:1px solid #ddd}
  h1{font-size:17px;margin:0 0 4px} .sub{color:#666;margin-bottom:12px}
  .c{border:1px solid #ddd;border-radius:8px;padding:9px 10px;margin-bottom:8px;
     cursor:pointer;background:#fff}
  .c.on{border-color:#d6336c;box-shadow:0 0 0 2px #d6336c33}
  .c b{font-size:15px} .m{display:grid;grid-template-columns:auto auto;gap:1px 12px;
     color:#444;margin-top:4px} a{color:#d6336c}
  label{display:block;margin:10px 0}
  .laps{float:right;background:#d6336c1a;color:#a61e4d;border-radius:10px;padding:0 8px;font-size:12px}
</style></head><body>
<div id="map"></div>
<div id="side">
  <h1>__TITLE__</h1><div class="sub">__SUB__</div>
  <label><input type="checkbox" id="tpl" checked> Show ideal shape</label>
  <div id="list"></div>
</div>
<script>
const C = __DATA__;
const O = __ORIGIN__;
const map = L.map('map');
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
  {maxZoom:19, attribution:'&copy; OpenStreetMap contributors'}).addTo(map);
L.circle(O.latlon, {radius:O.radius_m, color:'#1c7ed6', weight:1.5, fillOpacity:.04, dashArray:'4 4'})
  .addTo(map).bindTooltip('Allowed area for shape centre');
L.marker(O.latlon).addTo(map).bindTooltip(O.name);
(O.avoid || []).forEach(a => L.circle(a.latlon, {radius:a.radius_m, color:'#e03131', weight:1.5,
  fillColor:'#e03131', fillOpacity:.08}).addTo(map).bindTooltip('Avoided: ' + a.name));
let route, tpl, sel = 0;
function show(i){
  sel = i;
  if (route) route.remove(); if (tpl) tpl.remove();
  tpl = L.polyline(C[i].template, {color:'#555', weight:2, dashArray:'6 6'});
  if (document.getElementById('tpl').checked) tpl.addTo(map);
  const line = L.polyline(C[i].route, {color:'#d6336c', weight:4, opacity:.85});
  route = L.layerGroup([line,
    L.circleMarker(C[i].route[0], {radius:6, color:'#000'}).bindTooltip('Start / finish'),
    L.circleMarker(C[i].center, {radius:4, color:'#1c7ed6', fillOpacity:1}).bindTooltip('Shape centre'),
    ...C[i].signal_pts.map(p => L.circleMarker(p, {radius:5, color:'#f08c00', fillColor:'#ffd43b',
      fillOpacity:1, weight:2}).bindTooltip('Traffic light'))]).addTo(map);
  map.invalidateSize();
  map.fitBounds(line.getBounds(), {padding:[20,20], animate:false});
  document.querySelectorAll('.c').forEach((e,j)=>e.classList.toggle('on', j===i));
}
document.getElementById('tpl').onchange = () => show(sel);
document.getElementById('list').innerHTML = C.map((c,i)=>`
  <div class="c" onclick="show(${i})"><b>#${i+1}</b> &nbsp;${c.length_km.toFixed(2)} km
   ${c.laps > 1 ? `<span class="laps">${c.laps} × ${c.lap_km.toFixed(2)} km</span>` : '<span class="laps">1 lap</span>'}
   <div class="m"><span>Shape error</span><span>${c.shape_err.toFixed(0)} m (${(c.shape_err_rel*100).toFixed(1)}% of width)</span>
   <span>Reused path</span><span>${(c.repeat*100).toFixed(0)}%</span>
   <span>Traffic lights</span><span>${c.signals}${c.laps > 1 ? ` (${c.signals / c.laps} per lap)` : ''}</span>
   <span>Sharp turns</span><span>${c.turns_per_km.toFixed(1)} per km</span>
   <span>Width</span><span>${(c.width/1000).toFixed(1)} km</span>
   <span>Centre offset</span><span>${(c.center_dist/1000).toFixed(1)} km</span>
   <span>GPX</span><span><a href="${c.gpx}" onclick="event.stopPropagation()">download</a></span></div></div>`).join('');
show(0);
</script></body></html>
"""


def write_html(path: Path, title: str, subtitle: str, items: list, origin: dict):
    html = (HTML.replace("__TITLE__", escape(title))
                .replace("__SUB__", escape(subtitle))
                .replace("__ORIGIN__", json.dumps(origin).replace("</", "<\\/"))
                .replace("__DATA__", json.dumps(items)))
    path.write_text(html, encoding="utf-8")
