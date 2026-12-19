#!/usr/bin/env python3
"""
daily_run.py — Download today's forecast, compute "days warmer/colder," render the map.

This script is the daily workhorse of the Temperature Calendar Map project.
It runs once per day (either manually or via GitHub Actions) and produces a
single PNG image showing how many calendar days warmer or colder than the
normal temperature schedule each part of the US is.

Usage:
    python daily_run.py              # Normal run: download forecast, make map
    python daily_run.py --test       # Use fake data to test map rendering
    python daily_run.py --date 2026-07-04  # Pretend today is July 4 (uses current forecast)

What it does:
    1. Downloads the NDFD (National Digital Forecast Database) maximum
       temperature forecast for CONUS as a GRIB2 file
    2. Regrids it to match the climatology grid (0.25°)
    3. For each grid cell, finds what calendar date has that temperature
       as its normal high → computes the offset in days from today
       (positive = warmer than normal, negative = colder, all year)
    4. Renders a color-coded map and saves it as a PNG
"""

import os
import sys
import argparse
import warnings
from datetime import datetime, date, timedelta

import numpy as np
import xarray as xr
from scipy.ndimage import gaussian_filter
import matplotlib
matplotlib.use("Agg")  # Use non-interactive backend (no GUI window needed)
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
import matplotlib.patheffects as pe
import cartopy.crs as ccrs
import cartopy.feature as cfeature
import requests

from config import (
    CLIMATOLOGY_FILE, OUTPUT_DIR, CACHE_DIR,
    LON_WEST, LON_EAST, LAT_SOUTH, LAT_NORTH, GRID_SPACING,
    ANOMALY_MAX_DAYS, MAP_WIDTH_INCHES, MAP_HEIGHT_INCHES, MAP_DPI,
    REGIONS
)

# Suppress some noisy warnings from cartopy and cfgrib
warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", category=FutureWarning)


# =============================================================================
# STEP 1: DOWNLOAD THE NDFD FORECAST
# =============================================================================

def download_ndfd_maxt(cache_dir):
    """
    Download the NDFD maximum temperature forecast for CONUS.

    The NDFD is the National Digital Forecast Database — it's the gridded
    version of what you see on weather.gov. NOAA publishes it as GRIB2 files
    on their bulk data servers. We grab the "MaxT" (maximum temperature)
    field, which covers the next several days.

    We want the forecast for TODAY, which is typically the first time step
    in the MaxT file (the forecast for "today's high").

    Parameters
    ----------
    cache_dir : str
        Directory to save the downloaded GRIB2 file

    Returns
    -------
    str
        Path to the downloaded GRIB2 file, or None if download failed
    """
    os.makedirs(cache_dir, exist_ok=True)

    # The NDFD CONUS MaxT GRIB2 file URL.
    # This is the "VP.001-003" operational forecast for days 1-3.
    # The file contains multiple time steps; we'll extract the first one.
    url = ("https://tgftp.nws.noaa.gov/SL.us008001/ST.opnl/DF.gr2/"
           "DC.ndfd/AR.conus/VP.001-003/ds.maxt.bin")

    output_path = os.path.join(cache_dir, "ndfd_maxt.grib2")

    print("Downloading NDFD MaxT forecast...")
    print(f"  URL: {url}")

    try:
        response = requests.get(url, timeout=120, stream=True)
        response.raise_for_status()

        with open(output_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)

        size_mb = os.path.getsize(output_path) / (1024 * 1024)
        print(f"  Downloaded: {size_mb:.1f} MB → {output_path}")
        return output_path

    except requests.exceptions.RequestException as e:
        print(f"  ERROR downloading NDFD: {e}")
        print("  The NOAA server may be temporarily unavailable.")
        print("  This happens occasionally — try again in a few minutes.")
        return None


def load_ndfd_forecast(grib_path, run_date=None):
    """
    Open the NDFD GRIB2 file and extract the MaxT time step for run_date.

    The GRIB2 file contains forecasts for multiple days. Each MaxT step
    covers one daytime period and is stamped with the end of that period,
    00Z on the following day. We pick the step whose period falls on
    run_date, so the map's date and its forecast always agree. If no step
    matches (or run_date is None), we fall back to the first step.

    The NDFD uses Fahrenheit natively for the US, so no unit conversion
    is needed — our climatology is also in Fahrenheit.

    Parameters
    ----------
    grib_path : str
        Path to the downloaded GRIB2 file

    Returns
    -------
    tuple of (numpy.ndarray, numpy.ndarray, numpy.ndarray)
        (lons_2d, lats_2d, temperatures) — all 2D arrays on the NDFD native grid
    """
    import cfgrib

    print("Reading NDFD GRIB2 file...")

    # Open the GRIB2 file. cfgrib returns an xarray Dataset.
    # The NDFD may have multiple "messages" (time steps) in one file.
    # We open them all and grab the first valid time.
    try:
        ds = xr.open_dataset(
            grib_path,
            engine="cfgrib",
            backend_kwargs={"indexpath": ""}  # Don't create index files
        )
    except Exception as e:
        print(f"  Error opening GRIB2 with default settings: {e}")
        print("  Trying alternative approach...")
        ds = xr.open_dataset(
            grib_path,
            engine="cfgrib",
            backend_kwargs={
                "indexpath": "",
                "errors": "ignore"
            }
        )

    # --- DIAGNOSTICS: Print everything so we can see what cfgrib gave us ---
    print(f"\n  === GRIB2 DIAGNOSTICS ===")
    print(f"  Data variables: {list(ds.data_vars)}")
    print(f"  Coordinates: {list(ds.coords)}")
    print(f"  Dimensions: {dict(ds.dims)}")
    for coord_name in ds.coords:
        c = ds.coords[coord_name]
        if c.size > 1:
            print(f"  Coord '{coord_name}': shape={c.shape}, "
                  f"min={float(c.min()):.4f}, max={float(c.max()):.4f}, "
                  f"dtype={c.dtype}")
        else:
            print(f"  Coord '{coord_name}': scalar value={float(c):.4f}")
    print(f"  =========================\n")

    # Find the temperature variable
    temp_var = None
    for var_name in ["tmax", "t2m", "unknown", "maxt"]:
        if var_name in ds.data_vars:
            temp_var = var_name
            break

    if temp_var is None:
        temp_var = list(ds.data_vars)[0]
        print(f"  Note: Using variable '{temp_var}' (couldn't find expected name)")

    data = ds[temp_var]
    print(f"  Variable '{temp_var}' dims: {data.dims}, shape: {data.shape}")

    # If there are multiple time steps, take the one for run_date.
    # A MaxT step is stamped with the END of its daytime period (00Z the
    # next day), so one second before that stamp falls on the forecast day.
    step_dim = next((d for d in ("time", "step", "valid_time")
                     if d in data.dims), None)
    if step_dim is not None:
        step_index = 0
        if run_date is not None and "valid_time" in data.coords:
            period_ends = np.atleast_1d(data["valid_time"].values)
            period_days = (period_ends - np.timedelta64(1, "s")).astype("datetime64[D]")
            matches = np.where(period_days == np.datetime64(run_date))[0]
            if len(matches) > 0:
                step_index = int(matches[0])
            else:
                print(f"  NOTE: no MaxT step for {run_date} in the file "
                      f"(steps cover {period_days[0]} to {period_days[-1]}); "
                      f"using the first step.")
            print(f"  Using MaxT step {step_index} "
                  f"(daytime period of {period_days[step_index]})")
        data = data.isel({step_dim: step_index})

    temps = data.values

    # --- EXTRACT COORDINATES ---
    # NDFD GRIB2 files are typically on a Lambert Conformal grid.
    # cfgrib usually provides 2D latitude and longitude arrays as coordinates,
    # even though the grid dimensions are named x/y or something else.
    # We need to find the GEOGRAPHIC (degree) coordinates, not projected ones.

    lats = None
    lons = None

    # Check for 2D geographic coordinate arrays (most common for NDFD)
    if "latitude" in ds.coords and "longitude" in ds.coords:
        lats = ds.coords["latitude"].values
        lons = ds.coords["longitude"].values
    elif "lat" in ds.coords and "lon" in ds.coords:
        lats = ds.coords["lat"].values
        lons = ds.coords["lon"].values

    # If we found geographic coords, check their shape and range
    if lats is not None:
        print(f"  Lat array: shape={lats.shape}, range=[{np.nanmin(lats):.2f}, {np.nanmax(lats):.2f}]")
        print(f"  Lon array: shape={lons.shape}, range=[{np.nanmin(lons):.2f}, {np.nanmax(lons):.2f}]")

        # Convert longitude from 0-360 to -180-180 if needed
        if np.nanmax(lons) > 180:
            print(f"  Converting longitude from 0-360 to -180/180 range")
            lons = np.where(lons > 180, lons - 360, lons)
            print(f"  Lon after conversion: range=[{np.nanmin(lons):.2f}, {np.nanmax(lons):.2f}]")

        # Check for projected coordinates disguised as lat/lon
        # (values in meters instead of degrees)
        if np.nanmax(np.abs(lats)) > 90 or np.nanmax(np.abs(lons)) > 360:
            print(f"  WARNING: Coordinates look like projected (meters), not geographic (degrees).")
            print(f"  Falling back to x/y coordinate reconstruction.")
            lats = None  # Force fallback below

    # Fallback: if no geographic coords found, try x/y
    if lats is None:
        if "y" in ds.coords and "x" in ds.coords:
            x = ds.coords["x"].values
            y = ds.coords["y"].values
            print(f"  Using x/y coordinates: x range=[{x.min():.2f}, {x.max():.2f}], "
                  f"y range=[{y.min():.2f}, {y.max():.2f}]")

            # These are projected coordinates — we need to convert to lat/lon.
            # But this is complex and depends on the projection parameters.
            # Instead, let's try to get lat/lon from cfgrib differently.
            raise ValueError(
                f"GRIB file has only projected (x/y) coordinates, not geographic (lat/lon). "
                f"Available coords: {list(ds.coords)}. "
                f"Try: pip install eccodes; or check if the GRIB file is valid."
            )
        else:
            raise ValueError(f"Cannot find lat/lon coordinates. Available: {list(ds.coords)}")

    # --- VERIFY DATA-COORDINATE ALIGNMENT ---
    # The data array and lat/lon arrays must have matching shapes.
    # If lat/lon are 2D, they should match the data shape exactly.
    # If lat/lon are 1D, they define the grid axes.
    print(f"  Data shape: {temps.shape}")
    print(f"  Lat shape:  {lats.shape}")
    print(f"  Lon shape:  {lons.shape}")

    if lats.ndim == 2 and temps.ndim == 2:
        if lats.shape != temps.shape:
            print(f"  WARNING: Shape mismatch — lat {lats.shape} vs data {temps.shape}")
            print(f"  Attempting transpose...")
            if lats.shape == temps.shape[::-1]:
                temps = temps.T
                print(f"  Transposed data to {temps.shape}")

    # --- SANITY CHECK: spot-check coordinate-data alignment ---
    # The warmest cell should be in the southern half of the grid.
    # If it's in the northern half, something is flipped.
    if lats.ndim == 2:
        valid_temps = np.where(np.isnan(temps), -999, temps)
        warmest_idx = np.unravel_index(np.argmax(valid_temps), temps.shape)
        warmest_lat = lats[warmest_idx]
        warmest_lon = lons[warmest_idx]
        warmest_temp = temps[warmest_idx]

        coldest_temps = np.where(np.isnan(temps), 999, temps)
        coldest_idx = np.unravel_index(np.argmin(coldest_temps), temps.shape)
        coldest_lat = lats[coldest_idx]
        coldest_temp = temps[coldest_idx]

        print(f"\n  Warmest cell: {warmest_temp:.1f} at lat={warmest_lat:.2f}, lon={warmest_lon:.2f}")
        print(f"  Coldest cell: {coldest_temp:.1f} at lat={coldest_lat:.2f}")
        print(f"  (Warmest should be in southern US, coldest in northern US)")

    # NDFD temps may be in Kelvin — check and convert if needed
    sample_mean = np.nanmean(temps)

    if sample_mean > 200:
        print(f"  Converting from Kelvin (sample mean: {sample_mean:.1f}K)")
        temps = (temps - 273.15) * 9 / 5 + 32
    elif sample_mean < 60 and sample_mean > -30:
        print(f"  Converting from Celsius (sample mean: {sample_mean:.1f}°C)")
        temps = temps * 9 / 5 + 32
    else:
        print(f"  Temperatures appear to be in Fahrenheit (sample mean: {sample_mean:.1f}°F)")

    print(f"  Final temp range: {np.nanmin(temps):.0f}°F to {np.nanmax(temps):.0f}°F")

    ds.close()
    return lons, lats, temps


# =============================================================================
# STEP 2: REGRID FORECAST TO MATCH CLIMATOLOGY
# =============================================================================

def regrid_to_climatology(fcst_lons, fcst_lats, fcst_temps, clim_lons, clim_lats):
    """
    Regrid the high-resolution NDFD forecast to match the climatology grid.

    The NDFD grid is ~2.5 km resolution and the climatology is 0.25° (~28 km).
    We use scipy's griddata to interpolate the forecast onto the coarser grid.
    This is necessary because we need the forecast and climatology to be on
    the same grid to do cell-by-cell comparisons.

    Parameters
    ----------
    fcst_lons, fcst_lats : numpy.ndarray
        NDFD grid coordinates (may be 1D or 2D)
    fcst_temps : numpy.ndarray
        NDFD forecast temperatures (2D)
    clim_lons, clim_lats : numpy.ndarray
        1D arrays defining the climatology grid

    Returns
    -------
    numpy.ndarray
        Forecast temperatures on the climatology grid, shape (len(clim_lats), len(clim_lons))
    """
    from scipy.interpolate import griddata

    print("Regridding forecast to climatology grid...")

    # Create the target grid (2D mesh)
    target_lon, target_lat = np.meshgrid(clim_lons, clim_lats)

    # The NDFD coordinates might be 1D or 2D depending on the projection.
    # We need them as matching 1D arrays of (lon, lat) pairs.
    if fcst_lons.ndim == 1 and fcst_lats.ndim == 1:
        # Regular grid — create mesh then flatten
        flon2d, flat2d = np.meshgrid(fcst_lons, fcst_lats)
    elif fcst_lons.ndim == 2 and fcst_lats.ndim == 2:
        flon2d, flat2d = fcst_lons, fcst_lats
    else:
        # Mixed dimensions — try to make it work
        flon2d = np.broadcast_to(fcst_lons, fcst_temps.shape)
        flat2d = np.broadcast_to(fcst_lats, fcst_temps.shape)

    # Flatten everything for griddata
    source_points = np.column_stack([flon2d.ravel(), flat2d.ravel()])
    source_values = fcst_temps.ravel()

    # Remove NaN values (ocean/border cells in NDFD)
    valid = ~np.isnan(source_values)
    source_points = source_points[valid]
    source_values = source_values[valid]

    # Interpolate
    regridded = griddata(
        source_points,
        source_values,
        (target_lon, target_lat),
        method="linear"
    )

    # Fill coastal NaN cells with nearest-neighbor
    nan_mask = np.isnan(regridded)
    if np.any(nan_mask):
        nearest = griddata(
            source_points, source_values,
            (target_lon, target_lat),
            method="nearest"
        )
        regridded[nan_mask] = nearest[nan_mask]

    valid_pct = 100 * np.sum(~np.isnan(regridded)) / regridded.size
    print(f"  Regridded to {regridded.shape[0]}×{regridded.shape[1]}, "
          f"{valid_pct:.0f}% valid cells")

    # Sanity check: are the warmest cells in the southern part of the grid?
    valid_regridded = np.where(np.isnan(regridded), -999, regridded)
    warmest_idx = np.unravel_index(np.argmax(valid_regridded), regridded.shape)
    warmest_lat = clim_lats[warmest_idx[0]]
    warmest_lon = clim_lons[warmest_idx[1]]
    warmest_val = regridded[warmest_idx]
    print(f"  Regridded warmest cell: {warmest_val:.1f}°F at "
          f"lat={warmest_lat:.2f}, lon={warmest_lon:.2f}")
    print(f"  (Should be in southern US for a typical March day)")

    return regridded


# =============================================================================
# STEP 3: COMPUTE THE DAY-OFFSET ANOMALY
# =============================================================================

def compute_day_anomaly(forecast_grid, clim_normals, today_doy):
    """
    For each grid cell, find how many calendar days warmer or colder than
    schedule the forecast temperature is.

    This is the core algorithm. For each cell:
      1. Look at the 365-day climatological normal curve
      2. Determine if today is on the ascending (warming) or descending
         (cooling) branch of the annual cycle
      3. Walk along the calendar on that branch, toward the annual peak if
         the forecast is warmer than today's normal and toward the annual
         trough if it is colder, until the normal matches the forecast
      4. The anomaly is the number of days walked, signed by temperature:
         positive = warmer than normal, negative = colder than normal

    The sign follows temperature, not calendar direction. In spring a warm
    day matches a LATER date and in fall it matches an EARLIER date; both
    come out positive, so red always means warmer than normal.

    Parameters
    ----------
    forecast_grid : numpy.ndarray
        2D array of forecast high temperatures (°F), shape (nlat, nlon)
    clim_normals : numpy.ndarray
        3D array of climatological normals, shape (365, nlat, nlon)
    today_doy : int
        Day of year for today (1-365)

    Returns
    -------
    tuple of (numpy.ndarray, numpy.ndarray, numpy.ndarray)
        anomaly : 2D array of day offsets, same shape as forecast_grid.
            Positive = warmer than normal, negative = colder than normal.
        capped_max : 2D bool array, True where the forecast is at or above
            the warmest normal of the year (the anomaly is pinned to the
            distance to that date)
        capped_min : 2D bool array, True where the forecast is at or below
            the coldest normal of the year
    """
    print(f"Computing day-offset anomalies for day-of-year {today_doy}...")

    nlat, nlon = forecast_grid.shape
    n_days = clim_normals.shape[0]
    anomaly = np.full((nlat, nlon), np.nan)
    capped_max = np.zeros((nlat, nlon), dtype=bool)
    capped_min = np.zeros((nlat, nlon), dtype=bool)

    # Today's index (0-based)
    d0 = (today_doy - 1) % n_days  # Convert 1-based DOY to 0-based index

    for i in range(nlat):
        for j in range(nlon):
            fcst_t = forecast_grid[i, j]

            # Skip NaN cells (ocean, outside CONUS)
            if np.isnan(fcst_t):
                continue

            # Get the 365-day normal curve for this cell
            curve = clim_normals[:, i, j]

            if np.any(np.isnan(curve)):
                continue

            # Find the annual peak (warmest normal day)
            peak_day = int(np.argmax(curve))
            peak_temp = curve[peak_day]

            # Find the annual trough (coldest normal day)
            trough_day = int(np.argmin(curve))
            trough_temp = curve[trough_day]

            # Determine which branch of the annual cycle we're on.
            # Ascending = temperatures are generally rising (winter → summer)
            # Descending = temperatures are generally falling (summer → winter)
            if trough_day < peak_day:
                ascending = (d0 >= trough_day) and (d0 <= peak_day)
            else:
                ascending = (d0 >= trough_day) or (d0 <= peak_day)

            # Days from today to the peak and to the trough, walking along
            # today's branch. On the ascending branch the peak is ahead of us
            # and the trough behind; on the descending branch it is the other
            # way around.
            if ascending:
                days_to_peak = (peak_day - d0) % n_days
                days_to_trough = (d0 - trough_day) % n_days
            else:
                days_to_peak = (d0 - peak_day) % n_days
                days_to_trough = (trough_day - d0) % n_days

            # If the forecast is warmer than any normal day of the year, pin
            # the anomaly to the distance to the peak and flag the cell.
            if fcst_t >= peak_temp:
                anomaly[i, j] = min(days_to_peak, n_days - days_to_peak)
                capped_max[i, j] = True
                continue

            # If the forecast is colder than any normal day, pin it to the
            # distance to the trough and flag the cell.
            if fcst_t <= trough_temp:
                anomaly[i, j] = 0.0 - min(days_to_trough, n_days - days_to_trough)
                capped_min[i, j] = True
                continue

            # Warmer than today's normal → walk toward the peak.
            # Colder → walk toward the trough.
            today_normal = curve[d0]
            warmer = fcst_t >= today_normal
            n_steps = days_to_peak if warmer else days_to_trough

            # Walking toward the peak is forward in the calendar on the
            # ascending branch and backward on the descending branch; the
            # trough is the reverse.
            step = 1 if (ascending == warmer) else -1

            # Find the NEAREST crossing — the first place the curve hits
            # the forecast temperature as we walk outward from today.
            # If there is none, the forecast is beyond the range of this
            # branch and the endpoint (peak or trough) is the cap.
            distance = float(n_steps)
            for k in range(n_steps):
                v1 = curve[(d0 + step * k) % n_days] - fcst_t
                v2 = curve[(d0 + step * (k + 1)) % n_days] - fcst_t

                if v1 == 0:
                    distance = float(k)
                    break
                elif v1 * v2 < 0:
                    # Linear interpolation for fractional day
                    distance = k + abs(v1) / (abs(v1) + abs(v2))
                    break

            # A few coastal cells have one branch longer than half a year.
            # Report the shorter way around the calendar so no value can
            # exceed half a year.
            distance = min(distance, n_days - distance)

            anomaly[i, j] = distance if warmer else 0.0 - distance

    valid_pct = 100 * np.sum(~np.isnan(anomaly)) / anomaly.size
    print(f"  Valid cells: {valid_pct:.0f}%")
    print(f"  Anomaly range: {np.nanmin(anomaly):.0f} to "
          f"{np.nanmax(anomaly):+.0f} days")
    print(f"  Mean anomaly: {np.nanmean(anomaly):+.1f} days")
    print(f"  Cells above the yearly max normal: {capped_max.sum()}, "
          f"below the yearly min normal: {capped_min.sum()}")

    return anomaly, capped_max, capped_min


# =============================================================================
# STEP 4: RENDER THE MAP
# =============================================================================

def smooth_anomaly(anomaly, valid, sigma=1.5):
    """Gaussian smoothing that averages only valid cells.

    Dividing the filtered values by the filtered weights means cells outside
    `valid` neither pull their neighbors toward 0 nor push their own values
    in. Cells outside `valid` still get a value from nearby valid cells, so
    the color fill reaches the CONUS clip edge. Cells with no valid cell
    within reach come back NaN."""
    weights = valid.astype(float)
    num = gaussian_filter(np.where(valid, anomaly, 0.0), sigma=sigma)
    den = gaussian_filter(weights, sigma=sigma)
    out = np.full(anomaly.shape, np.nan)
    ok = den > 1e-3
    out[ok] = num[ok] / den[ok]
    return out


_CONUS_MASK_CACHE = {}


def conus_cell_mask(lon2d, lat2d):
    """True for grid cells whose center is inside the US outline the map is
    clipped to (Natural Earth 110m admin-0, the same file render_map uses).

    The climatology and the regridded forecast are filled out over the ocean
    by nearest-neighbor interpolation, and those offshore cells can carry
    day counts near the half-year cap. They are hidden by the clip, but
    before this mask they were smoothed into the coastal cells the map does
    show. Returns None if the outline cannot be loaded."""
    key = (lon2d.shape, float(lon2d.min()), float(lat2d.min()))
    if key in _CONUS_MASK_CACHE:
        return _CONUS_MASK_CACHE[key]
    import cartopy.io.shapereader as shpreader
    from matplotlib.path import Path as MplPath
    mask = None
    try:
        reader = shpreader.Reader(shpreader.natural_earth(
            resolution='110m', category='cultural', name='admin_0_countries'))
        us_geom = None
        for record in reader.records():
            if record.attributes.get('NAME') == 'United States of America' or \
               record.attributes.get('ISO_A2') == 'US':
                us_geom = record.geometry
                break
        if us_geom is not None:
            pts = np.column_stack([lon2d.ravel(), lat2d.ravel()])
            inside = np.zeros(len(pts), dtype=bool)
            polys = us_geom.geoms if hasattr(us_geom, 'geoms') else [us_geom]
            for poly in polys:
                inside |= MplPath(np.asarray(poly.exterior.coords)).contains_points(pts)
            mask = inside.reshape(lon2d.shape)
    except Exception as exc:
        print(f"  WARNING: could not build the CONUS cell mask ({exc}); "
              f"smoothing over every valid cell instead")
    _CONUS_MASK_CACHE[key] = mask
    return mask


def render_map(anomaly, clim_lons, clim_lats, run_date, output_path,
               region_name=None, region_extent=None,
               capped_max=None, capped_min=None):
    """
    Create a nice-looking map of the day-offset anomalies.

    Uses Cartopy for the map projection and Matplotlib for the rendering.
    Grid cells are shaded with a diverging colormap: blue for colder than
    normal for this date and red/orange for warmer than normal, at every
    time of year. Cells where the forecast is beyond the warmest or coldest
    normal of the year (so the day count is pinned) are hatched.

    Parameters
    ----------
    anomaly : numpy.ndarray
        2D array of day-offset anomalies, shape (nlat, nlon)
    clim_lons, clim_lats : numpy.ndarray
        1D coordinate arrays for the grid
    run_date : date
        The date this map represents (for the title)
    output_path : str
        Where to save the PNG
    region_name : str, optional
        Human-readable name of the region (e.g., "Southeast"). If None,
        renders the full CONUS map.
    region_extent : list, optional
        [west_lon, east_lon, south_lat, north_lat] for the regional crop.
        If None, uses the full CONUS extent.
    capped_max, capped_min : numpy.ndarray, optional
        2D bool arrays from compute_day_anomaly marking cells where the
        forecast is above the yearly max normal / below the yearly min
        normal. These are drawn as hatching.
    """
    is_regional = region_name is not None

    if is_regional:
        print(f"  Rendering {region_name}...")
    else:
        print("Rendering map...")

    # --- Set up the figure and map projection ---
    if is_regional and region_extent:
        w, e, s, n = region_extent
        aspect = (e - w) / (n - s)
        fig_w = 10
        fig_h = fig_w / aspect + 1.5  # Extra space for colorbar and labels
        fig = plt.figure(figsize=(fig_w, fig_h))
    else:
        fig = plt.figure(figsize=(MAP_WIDTH_INCHES, MAP_HEIGHT_INCHES))

    # Lambert Conformal Conic — the standard projection for US weather maps
    projection = ccrs.LambertConformal(
        central_longitude=-96,
        central_latitude=39,
        standard_parallels=(33, 45)
    )

    if is_regional:
        # Position axes using absolute inches so layout is consistent
        fig_h_setup = fig.get_figheight()
        ax_bottom = 1.5 / fig_h_setup    # 1.5" from bottom for colorbar + labels
        ax_top = 1.0 - 0.85 / fig_h_setup  # 0.85" from top for title + subtitle
        ax = fig.add_axes([0.02, ax_bottom, 0.96, ax_top - ax_bottom],
                          projection=projection)
    else:
        ax = fig.add_axes([0.02, 0.13, 0.96, 0.74], projection=projection)

    # Set the map extent
    if region_extent:
        w, e, s, n = region_extent
        ax.set_extent([w, e, s, n], crs=ccrs.PlateCarree())
    else:
        ax.set_extent([LON_WEST + 1, LON_EAST - 1, LAT_SOUTH + 1, LAT_NORTH - 1],
                      crs=ccrs.PlateCarree())

    # --- Add map features ---
    # Land and ocean background
    ax.add_feature(cfeature.LAND, facecolor="#f5f5f5", zorder=0)
    ax.add_feature(cfeature.OCEAN, facecolor="#e6f0f7", zorder=0)
    ax.add_feature(cfeature.LAKES, facecolor="#e6f0f7", edgecolor="#cccccc",
                   linewidth=0.5, zorder=1)

    # State borders
    ax.add_feature(cfeature.STATES, edgecolor="#888888", linewidth=0.5, zorder=3)

    # National border (thicker)
    ax.add_feature(cfeature.BORDERS, edgecolor="#444444", linewidth=1.0, zorder=3)

    # Coastlines
    ax.add_feature(cfeature.COASTLINE, edgecolor="#666666", linewidth=0.7, zorder=3)

    # --- Build the colormap ---
    # Custom diverging colormap: blue → white → red/orange
    # Blue = colder than normal for this time of year
    # Red = warmer than normal
    colors_neg = [
        "#08306b",  # very dark blue (-45)
        "#2171b5",  # medium blue (-30)
        "#6baed6",  # light blue (-15)
        "#c6dbef",  # very light blue (-5)
    ]
    colors_center = ["#f7f7f7"]  # near-white at zero
    colors_pos = [
        "#fcbba1",  # very light red (+5)
        "#fb6a4a",  # light red (+15)
        "#cb181d",  # medium red (+30)
        "#67000d",  # very dark red (+45)
    ]

    all_colors = colors_neg + colors_center + colors_pos
    n_bins = 256  # Smooth gradient
    cmap = mcolors.LinearSegmentedColormap.from_list(
        "temp_calendar", all_colors, N=n_bins
    )

    # --- Fixed display range ---
    abs_max = 150
    vmin = -abs_max
    vmax = abs_max
    tick_spacing = 30

    print(f"  Color scale: ±{abs_max} days (ticks every {tick_spacing})")

    # --- Plot the data ---
    lon2d, lat2d = np.meshgrid(clim_lons, clim_lats)
                   
    # Smooth the anomaly field slightly for cleaner contours.
    # Without this, contourf can produce very jagged edges from grid noise.
    # Only cells inside the clipped CONUS outline feed the smoothing, so the
    # hidden offshore cells cannot bleed into the coast.
    valid = ~np.isnan(anomaly)
    conus = conus_cell_mask(lon2d, lat2d)
    if conus is not None:
        valid &= conus
    anomaly_smooth = smooth_anomaly(anomaly, valid)

    # The color is smoothed and the hatch flags are not, so a small capped
    # patch inside a warm area could be drawn red under "below the yearly
    # min" hatching (or blue under "above the yearly max"). Keep hatching
    # only where the drawn color agrees. The map labels whole days, so a
    # cell counts as warm only if its smoothed value rounds to +1 or more.
    with np.errstate(invalid="ignore"):
        if capped_max is not None:
            capped_max = capped_max & (anomaly_smooth > -0.5)
        if capped_min is not None:
            capped_min = capped_min & (anomaly_smooth < 0.5)

    # Define contour levels: fine levels for the color fill, coarser for lines
    fill_levels = np.linspace(vmin, vmax, 91)   # Smooth color gradient

    # Contour line interval: every 5 days for small ranges, scaling up for large
    if abs_max <= 45:
        line_interval = 5
    elif abs_max <= 90:
        line_interval = 10
    else:
        line_interval = 15
    line_levels = np.arange(vmin, vmax + 1, line_interval)

    # Filled contours (smooth color field)
    filled = ax.contourf(
        lon2d, lat2d, anomaly_smooth,
        levels=fill_levels,
        cmap=cmap,
        vmin=vmin,
        vmax=vmax,
        transform=ccrs.PlateCarree(),
        zorder=2,
        extend="both"
    )

    # Contour lines every 5 days
    lines = ax.contour(
        lon2d, lat2d, anomaly_smooth,
        levels=line_levels,
        colors="#444444",
        linewidths=0.6 if is_regional else 0.4,
        transform=ccrs.PlateCarree(),
        zorder=2.5
    )

    # Hatch the cells where the forecast is outside the yearly range of
    # normals. There the day count is pinned to the distance to the warmest
    # or coldest normal date and cannot grow any further.
    hatch_layers = []
    for capped, hatch in [(capped_max, "///"), (capped_min, "\\\\\\")]:
        if capped is not None and capped.any():
            hatch_layers.append(ax.contourf(
                lon2d, lat2d, capped.astype(float),
                levels=[0.5, 1.5], hatches=[hatch], colors="none",
                transform=ccrs.PlateCarree(), zorder=2.8,
            ))

    # Label the contour lines
    clabels = ax.clabel(
        lines,
        inline=True,
        fontsize=9 if is_regional else 7,
        fmt="%+.0f",           # Show sign: "+10", "-15", etc.
        inline_spacing=5,
        colors="#333333"
    )

    # Clip contours to CONUS boundary so oceans and Canada/Mexico are clean.
    # For regional maps, also intersect with the viewport rectangle so data
    # from distant states doesn't bleed outside the axes frame.
    import cartopy.io.shapereader as shpreader
    from matplotlib.path import Path as MplPath
    from matplotlib.patches import PathPatch
    from shapely.geometry import Polygon as ShapelyPolygon
    from shapely.ops import unary_union

    shapefile = shpreader.natural_earth(
        resolution='110m', category='cultural', name='admin_0_countries'
    )
    reader = shpreader.Reader(shapefile)
    us_geom = None
    for record in reader.records():
        if record.attributes.get('NAME') == 'United States of America' or \
           record.attributes.get('ISO_A2') == 'US':
            us_geom = record.geometry
            break

    if us_geom is not None:
        projected_geom = projection.project_geometry(us_geom, ccrs.PlateCarree())

        # Build shapely polygons from the projected CONUS boundary
        conus_polys = []
        for geom in projected_geom.geoms:
            try:
                p = ShapelyPolygon(geom.exterior.coords)
                if p.is_valid:
                    conus_polys.append(p)
            except Exception:
                pass

        if conus_polys:
            conus_union = unary_union(conus_polys)

            if is_regional:
                # Intersect CONUS with viewport rectangle in projected coords
                x0, x1 = ax.get_xlim()
                y0, y1 = ax.get_ylim()
                viewport = ShapelyPolygon([
                    (x0, y0), (x1, y0), (x1, y1), (x0, y1)
                ])
                clip_geom = viewport.intersection(conus_union)
            else:
                clip_geom = conus_union

            # Convert the clip geometry to a matplotlib Path
            vertices = []
            codes = []

            def _add_polygon(poly):
                coords = list(poly.exterior.coords)
                vertices.extend(coords)
                codes.append(MplPath.MOVETO)
                codes.extend([MplPath.LINETO] * (len(coords) - 2))
                codes.append(MplPath.CLOSEPOLY)

            if clip_geom.geom_type == 'Polygon':
                _add_polygon(clip_geom)
            elif clip_geom.geom_type in ('MultiPolygon', 'GeometryCollection'):
                for g in clip_geom.geoms:
                    if g.geom_type == 'Polygon':
                        _add_polygon(g)

            if vertices:
                clip_path = MplPath(vertices, codes)
                clip_patch = PathPatch(
                    clip_path, transform=ax.transData, facecolor='none'
                )
                ax.add_patch(clip_patch)

                for artist in [filled, lines] + hatch_layers:
                    if hasattr(artist, 'collections'):
                        for col in artist.collections:
                            col.set_clip_path(clip_patch)
                    else:
                        artist.set_clip_path(clip_patch)

                if clabels:
                    for txt in clabels:
                        x, y = txt.get_position()
                        if not clip_path.contains_point((x, y)):
                            txt.remove()

    # --- Colorbar ---
    # Use absolute inch positions from bottom so spacing is consistent
    # regardless of figure height
    fig_h = fig.get_figheight()
    if is_regional:
        cbar_y = 0.88 / fig_h    # Colorbar ~0.88 inches from bottom
        legend_y = 0.16 / fig_h  # Hatch legend + credit ~0.16 inches from bottom
    else:
        cbar_y = 0.098
        legend_y = 0.018
    cbar_ax = fig.add_axes([0.15, cbar_y, 0.70, 0.025])
    cbar = fig.colorbar(filled, cax=cbar_ax, orientation="horizontal")
    cbar.set_label("Days Warmer (+) or Colder (−) Than the Normal Temperature Schedule",
                   fontsize=11, fontweight="bold", labelpad=8)
    cbar.set_ticks(np.arange(vmin, vmax + 1, tick_spacing))
    cbar.ax.tick_params(labelsize=10)

    # --- Title ---
    date_str = run_date.strftime("%A, %B %-d, %Y")
    if is_regional:
        title = f"Temperature Calendar Anomaly: {region_name}"
        subtitle = date_str
    else:
        title = f"Temperature Calendar Anomaly: {date_str}"
        subtitle = ("How many calendar days warmer or colder than normal is each "
                    "location's forecast high?")

    ax.set_title(title, fontsize=16, fontweight="bold", pad=32)
    if is_regional:
        subtitle_y = 1.0 - (0.55 / fig_h)  # ~0.55 inches from top
    else:
        subtitle_y = 0.88
    fig.text(0.5, subtitle_y, subtitle, ha="center", fontsize=10, color="#555555",
             style="italic")

    # --- Hatch legend (below the colorbar label) ---
    # Swatch sizes are set in inches so they look the same on the national
    # map and on the regional crops, whose figure heights differ.
    from matplotlib.patches import Rectangle
    fig_w = fig.get_figwidth()
    swatch_w = 0.34 / fig_w
    swatch_h = 0.11 / fig_h
    for sx, sh, lbl in [
        (0.29, "///", "Above climatological max"),
        (0.555, "\\\\\\", "Below climatological min"),
    ]:
        fig.add_artist(Rectangle(
            (sx, legend_y - swatch_h / 2), swatch_w, swatch_h,
            transform=fig.transFigure,
            facecolor="white", edgecolor="black", linewidth=0.5, hatch=sh,
        ))
        fig.text(sx + swatch_w + 0.005, legend_y, lbl,
                 fontsize=8, va="center", ha="left")

    # --- Credit line ---
    fig.text(0.98, legend_y, "Data: NWS NDFD / ACIS 1991-2020 Normals",
             ha="right", va="center", fontsize=7, color="#999999")

    # --- Save ---
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    fig.savefig(output_path, dpi=MAP_DPI,
                facecolor="white", edgecolor="none")
    plt.close(fig)

    size_kb = os.path.getsize(output_path) / 1024
    print(f"  Saved: {output_path} ({size_kb:.0f} KB)")


# =============================================================================
# TEST MODE — Render a map with synthetic data
# =============================================================================

def run_test_mode(run_date):
    """
    Create a test map using synthetic data so you can see the map rendering
    without needing to download a real forecast.
    """
    print("=" * 60)
    print("TEST MODE — Rendering map with synthetic data")
    print("=" * 60)

    # Load the climatology just to get the grid coordinates
    if not os.path.exists(CLIMATOLOGY_FILE):
        print(f"ERROR: Climatology file not found: {CLIMATOLOGY_FILE}")
        print("Run build_climatology.py first!")
        sys.exit(1)

    ds = xr.open_dataset(CLIMATOLOGY_FILE)
    clim_lons = ds.longitude.values
    clim_lats = ds.latitude.values

    # Create synthetic anomaly data for testing:
    # A smooth gradient from -30 (northwest) to +30 (southeast)
    # with some random noise added
    nlat, nlon = len(clim_lats), len(clim_lons)
    lon2d, lat2d = np.meshgrid(
        np.linspace(-1, 1, nlon),
        np.linspace(1, -1, nlat)
    )

    # Gradient + noise
    np.random.seed(42)
    synthetic = (lon2d + lat2d) * 15 + np.random.normal(0, 5, (nlat, nlon))

    # Mask out ocean (cells where climatology is NaN on July 1)
    clim_sample = ds.normal_maxt.sel(day_of_year=182).values
    synthetic[np.isnan(clim_sample)] = np.nan

    ds.close()

    output_path = os.path.join(OUTPUT_DIR, "temp_anomaly_TEST.png")
    render_map(synthetic, clim_lons, clim_lats, run_date, output_path)

    print("\n" + "=" * 60)
    print("TEST COMPLETE")
    print("=" * 60)
    print(f"Check the test map at: {output_path}")
    print("If it looks good, run without --test for a real forecast map.")


# =============================================================================
# MAIN
# =============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Generate the daily Temperature Calendar Map."
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Render a test map with synthetic data (no forecast download)"
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="Override today's date (format: YYYY-MM-DD). "
             "Useful for testing. The forecast is still the current one, "
             "but the day-of-year calculation uses this date."
    )
    args = parser.parse_args()

    # Determine the run date
    if args.date:
        try:
            run_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError:
            print(f"ERROR: Invalid date format '{args.date}'. Use YYYY-MM-DD.")
            sys.exit(1)
    else:
        run_date = date.today()

    # Day of year (1-365, no leap day handling for simplicity)
    today_doy = run_date.timetuple().tm_yday
    if today_doy > 365:
        today_doy = 365  # Leap day → treat as Dec 31

    print(f"\nTemperature Calendar Map — {run_date.strftime('%A, %B %-d, %Y')}")
    print(f"Day of year: {today_doy}\n")

    # Create output directory
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # TEST MODE
    if args.test:
        run_test_mode(run_date)
        return

    # --- FULL RUN ---

    # 1. Check that climatology exists
    if not os.path.exists(CLIMATOLOGY_FILE):
        print(f"ERROR: Climatology file not found: {CLIMATOLOGY_FILE}")
        print("You need to run build_climatology.py first!")
        sys.exit(1)

    # 2. Load climatology
    print("Loading climatology...")
    ds = xr.open_dataset(CLIMATOLOGY_FILE)
    clim_normals = ds.normal_maxt.values      # shape: (365, nlat, nlon)
    clim_lons = ds.longitude.values            # shape: (nlon,)
    clim_lats = ds.latitude.values             # shape: (nlat,)
    ds.close()
    print(f"  Climatology grid: {clim_normals.shape}")

    # 3. Download forecast
    os.makedirs(CACHE_DIR, exist_ok=True)
    grib_path = download_ndfd_maxt(CACHE_DIR)
    if grib_path is None:
        print("Cannot proceed without forecast data. Exiting.")
        sys.exit(1)

    # 4. Load and parse the forecast
    fcst_lons, fcst_lats, fcst_temps = load_ndfd_forecast(grib_path, run_date)

    # 5. Regrid forecast to climatology grid
    forecast_regridded = regrid_to_climatology(
        fcst_lons, fcst_lats, fcst_temps,
        clim_lons, clim_lats
    )

    # 6. Compute anomalies
    anomaly, capped_max, capped_min = compute_day_anomaly(
        forecast_regridded, clim_normals, today_doy
    )

    # 7. Render the national map at full 300 DPI
    latest_path = os.path.join(OUTPUT_DIR, "temp_anomaly_latest.png")
    render_map(anomaly, clim_lons, clim_lats, run_date, latest_path,
               capped_max=capped_max, capped_min=capped_min)

    # 8. Create a lightweight archive copy (150 DPI JPEG, ~100-200 KB)
    # This is what the archive gallery page shows. Full-res PNGs are only
    # kept as "latest" so the repo doesn't balloon over time.
    from PIL import Image
    archive_dir = os.path.join(OUTPUT_DIR, "archive")
    os.makedirs(archive_dir, exist_ok=True)

    archive_path = os.path.join(
        archive_dir,
        f"temp_anomaly_{run_date.strftime('%Y%m%d')}.jpg"
    )

    print("Creating archive JPEG...")
    img = Image.open(latest_path)
    # Resize to 150 DPI equivalent (half of 300 DPI in each dimension)
    new_size = (img.width // 2, img.height // 2)
    img_resized = img.resize(new_size, Image.LANCZOS)
    img_resized = img_resized.convert("RGB")  # JPEG doesn't support alpha
    img_resized.save(archive_path, "JPEG", quality=85, optimize=True)

    archive_kb = os.path.getsize(archive_path) / 1024
    print(f"  Archive JPEG: {archive_path} ({archive_kb:.0f} KB)")

    # 9. Render regional crops (full 300 DPI, latest only — no archive)
    print(f"\nRendering {len(REGIONS)} regional maps...")
    regional_dir = os.path.join(OUTPUT_DIR, "regions")
    os.makedirs(regional_dir, exist_ok=True)

    for region_key, region_info in REGIONS.items():
        latest_region_path = os.path.join(
            regional_dir,
            f"temp_anomaly_{region_key}_latest.png"
        )

        render_map(
            anomaly, clim_lons, clim_lats, run_date, latest_region_path,
            region_name=region_info["name"],
            region_extent=region_info["extent"],
            capped_max=capped_max, capped_min=capped_min
        )

    # 10. Done!
    print("\n" + "=" * 60)
    print("DAILY RUN COMPLETE")
    print("=" * 60)
    print(f"National (300 DPI): {latest_path}")
    print(f"Archive  (150 DPI): {archive_path}")
    print(f"Regional maps:      {regional_dir}/")

    # Clean up the GRIB file to save disk space
    try:
        os.remove(grib_path)
        print("Cleaned up GRIB file.")
    except OSError:
        pass


if __name__ == "__main__":
    main()
