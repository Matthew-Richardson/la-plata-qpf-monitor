"""NOAA WPC Day 1-3 snowfall probabilities by La Plata County elevation band."""
import io,json,math
from pathlib import Path
import numpy as np
from PIL import Image
import requests
from shapely import contains_xy
from shapely.geometry import Point, shape
from qpf_monitor import county, fetch

SNOW="https://mapservices.weather.noaa.gov/vector/rest/services/precip/wpc_prob_winter_precip/MapServer"
ELEVATION="https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer"
LAYERS={"Day 1":{4:1,8:2,12:3},"Day 2":{4:6,8:7,12:8},"Day 3":{4:11,8:12,12:13}}
PROBS={"Slight (10-39%)":10,"Moderate (40-69%)":40,"High (70-100%)":70}
BANDS=(("Below 7,000 ft",None,7000),("7,000–9,000 ft",7000,9000),("Above 9,000 ft",9000,None))
SNOW_POINTS=json.loads((Path(__file__).parent/"assets/rrfs/snow-points.json").read_text())["points"]

def elevation_grid(geom,session=requests):
    """Download a compact USGS 3DEP elevation raster covering the county."""
    bbox=",".join(str(n) for n in geom.bounds)
    response=session.get(ELEVATION+"/exportImage",params={
        "bbox":bbox,"bboxSR":4326,"imageSR":4326,"size":"384,384",
        "format":"tiff","pixelType":"F32","noData":-9999,"f":"json"},timeout=90)
    response.raise_for_status(); doc=response.json()
    if "error" in doc: raise RuntimeError(str(doc["error"]))
    raster=session.get(doc["href"],timeout=90); raster.raise_for_status()
    values=np.asarray(Image.open(io.BytesIO(raster.content)),dtype=float)
    extent=doc["extent"]; height,width=values.shape
    xs=np.linspace(extent["xmin"],extent["xmax"],width,endpoint=False)+(extent["xmax"]-extent["xmin"])/(2*width)
    ys=np.linspace(extent["ymax"],extent["ymin"],height,endpoint=False)-(extent["ymax"]-extent["ymin"])/(2*height)
    xx,yy=np.meshgrid(xs,ys)
    valid=np.isfinite(values) & (values>-1000) & contains_xy(geom,xx,yy)
    if not valid.any(): raise RuntimeError("USGS 3DEP returned no elevation pixels inside La Plata County")
    return xx,yy,values*3.28084,valid

def elevation_rows(polygons,grid):
    """Return strongest WPC category with meaningful coverage in each band."""
    xx,yy,elev_ft,county_mask=grid
    result={label:[] for label,_,_ in BANDS}
    for label,low,high in BANDS:
        band=county_mask
        if low is not None: band=band & (elev_ft>=low)
        if high is not None: band=band & (elev_ft<high)
        band_count=int(band.sum())
        minimum=max(4,math.ceil(band_count*0.005))
        strongest={}
        for polygon,row in polygons:
            overlap=band & contains_xy(polygon,xx,yy)
            if int(overlap.sum())>=minimum:
                threshold=row["threshold_in"]
                if row["minimum_probability_pct"]>strongest.get(threshold,0): strongest[threshold]=row["minimum_probability_pct"]
        result[label]=[{"threshold_in":threshold,"minimum_probability_pct":pct}
                       for threshold,pct in sorted(strongest.items())]
    return result

def point_rows(polygons_by_day,points=SNOW_POINTS):
    """Return strongest WPC category at each named RRFS snow point."""
    result={}
    for item in points:
        location=Point(item["lon"],item["lat"])
        days={}
        for day,polygons in polygons_by_day.items():
            strongest={}
            for polygon,row in polygons:
                if polygon.covers(location):
                    threshold=row["threshold_in"]
                    strongest[threshold]=max(strongest.get(threshold,0),row["minimum_probability_pct"])
            days[day]=[{"threshold_in":threshold,"minimum_probability_pct":strongest.get(threshold,0)}
                       for threshold in (4,8,12)]
        result[item["name"]]=days
    return result

def snow_features(url, params):
    """WPC snowfall layers reject resultOffset/resultRecordCount."""
    doc=fetch(url+"/query",{**params,"f":"geojson"})
    if doc.get("type")!="FeatureCollection" or not isinstance(doc.get("features"),list):
        raise RuntimeError("Expected snowfall GeoJSON from "+url)
    if doc.get("exceededTransferLimit") or doc.get("properties",{}).get("exceededTransferLimit"):
        raise RuntimeError("Snowfall response exceeded the transfer limit: "+url)
    return doc["features"]


def snow_report(analysis):
    """A failed optional source is unavailable, not an empty valid forecast."""
    try:
        return analysis()
    except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
        print(f"::warning::WPC snowfall probabilities unavailable: {exc}")
        return {"source":SNOW,"active":False,"unavailable":True,
                "periods":{},"point_probabilities":{},"elevation_bands":{}}


def analyze(geom,query=snow_features,elevation=elevation_grid,points=SNOW_POINTS):
    bbox=",".join(str(n) for n in geom.bounds)
    periods={}; polygons_by_day={}
    for day,layers in LAYERS.items():
        observations=[]; polygons=[]
        for inches,layer in layers.items():
            fs=query(f"{SNOW}/{layer}",{
                "where":"1=1","outFields":"outlook,issue_time,start_time,end_time",
                "geometry":bbox,"geometryType":"esriGeometryEnvelope","inSR":4326,
                "spatialRel":"esriSpatialRelIntersects","outSR":4326,"returnGeometry":"true"})
            for ft in fs:
                g=shape(ft["geometry"])
                if not g.is_valid:g=g.buffer(0)
                if g.is_empty or not g.intersects(geom):continue
                category=ft["properties"].get("outlook")
                if category not in PROBS: raise ValueError(f"Unexpected NOAA snow probability class: {category!r}")
                row={"threshold_in":inches,"category":category,"minimum_probability_pct":PROBS[category]}
                observations.append(row); polygons.append((g,row))
        periods[day]=sorted(observations,key=lambda r:(r["threshold_in"],r["minimum_probability_pct"]),reverse=True)
        polygons_by_day[day]=polygons
    active=any(periods.values())
    bands={}
    if active:
        grid=elevation(geom)
        bands={day:elevation_rows(polygons,grid) for day,polygons in polygons_by_day.items()}
    return {"source":SNOW,"elevation_source":ELEVATION,
            "scope":"WPC probability polygons summarized at named points and by USGS 3DEP elevation band within La Plata County",
            "periods":periods,"point_probabilities":point_rows(polygons_by_day,points) if active else {},
            "elevation_bands":bands,"active":active}

def main():
    file=Path("data/latest.json"); report=json.loads(file.read_text())
    snow=snow_report(lambda: analyze(county())); report["snow"]=snow
    file.write_text(json.dumps(report,indent=2)+"\n")
    md=Path("data/latest.md")
    lines=["","## WPC Day 1–3 snowfall probability by elevation",""]
    if snow.get("unavailable"):
        lines.append("Current WPC snowfall probabilities unavailable; see run log. NWS forecast and advisory checks continue.")
    elif snow["active"]:
        lines.extend(["","### Named-point probabilities",""])
        for name,days in snow["point_probabilities"].items():
            for day,rows in days.items():
                active=[r for r in rows if r["minimum_probability_pct"]]
                if active:
                    lines.append(f"- {name}, {day}: "+", ".join(
                        f"≥{r['threshold_in']} in at ≥{r['minimum_probability_pct']}%" for r in active))
        lines.extend(["","### Elevation-band coverage",""])
        for day,bands in snow["elevation_bands"].items():
            for label,rows in bands.items():
                if rows: lines.append(f"- {day}, {label}: "+", ".join(f"≥{r['threshold_in']} in at ≥{r['minimum_probability_pct']}%" for r in rows))
    else: lines.append("No WPC ≥10% probability polygon for ≥4 in snowfall intersects the county in Days 1–3. Lighter snow remains possible.")
    md.write_text(md.read_text().rstrip()+"\n"+"\n".join(lines)+"\n")

if __name__=="__main__":main()
