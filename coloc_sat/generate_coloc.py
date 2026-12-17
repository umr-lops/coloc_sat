import os.path
import logging
from .tools import (
    call_meta_class,
    get_all_comparison_files,
    extract_name_from_meta_class,
    read_listing_lines,
    set_config,
    edit_config,
    load_config,
)
from .intersection import ProductIntersection
from .sar_meta import GetSarMeta
import numpy as np
import pandas as pd
from pathlib import Path

logger = logging.getLogger(__name__)


def _has_common_area(coloc_ds):
    """
    True if the co-location dataset has a common zone with a strictly positive area.

    The written common zone (`polygon_common_zone`) can degenerate to a POINT or a
    LINESTRING (area 0) when the two footprints only touch, e.g. a SAR swath against
    the edge of a daily regular grid cell.
    """
    try:
        area = float(coloc_ds.attrs.get("area_intersection", "nan"))
    except (TypeError, ValueError):
        return False
    return area > 0


class GenerateColoc:
    """
    Class that generates co-locations. It can create listings of co-located products and/or generate co-location products.
    Some arguments of this class are expressed as keyword arguments because there are 2 use options.
    For the first option (comparison between a product and a whole dataset), arguments are `ds_name`, `input_ds`,
    `level`.
    For the second option (comparison between 2 products), argument is `product2_id`.

    Parameters
    ----------
    product1_id : str
        Path of a product for which we want to create a listing of its co-located products and/or generate a co-location product.
        If it is a SAR Level-1 product, only a listing of its co-located files will be done.
    destination_folder: str
        Folder path where listing and / or co-location products will be created
    delta_time : int
        Maximum time (in minutes) that can separate two product acquisitions.
    minimal_area : int | str
        Minimal intersection area restricted for a valid co-location. If it is an integer, so it is expressed in
        square kilometers. If it is a string, so the unit can be expressed as follows: `1600km2` or `1600000000m2`.
    listing: bool
        True if a listing of the co-located_files must be created. Default value is False
    product_generation: bool
        True if a co-location product must be created. Default value is True

    Keyword Arguments
    -----------------
    - For the first option (comparison between a product and a whole dataset):
        ds_name : str | None
            Name of the dataset to be compared. Choices can be 'S1', 'RS2', 'RCM', 'HY2', 'ASCAT', 'ERA5', 'WS', 'SMOS', 'SMAP'.
        input_ds : str | list[str] | None, optional
            Optional. Used if it is needed to compare with a subset of products. This subset can be a subset of product paths
            or a text file that contains the different paths. If not specified, the default value is None.
            NOTE: The subset of products must belong to the mission specified in the `ds_name` argument.
        level : int | None, optional
            When `ds_name` is SAR, specify the value of the product level. If it is None, get all SAR levels.
            It is useless to give it a value when `ds_name` is something other than a SAR ('S1', 'RS2', 'RCM').
            Values can be 1, 2, or None (default value).

    - For the second option (comparison between 2 products):
        product2_id : str | None
            Path of the product that must be compared with `product1`.

    Optional Arguments
    ------------------
    listing_filename : str | None, optional
        Name of the listing file that must be created. It is useless to specify one if `listing` is False.
        Default value is None.
    colocation_filename : str | None, optional
        Name of the co-location product that must be created. It is useless to specify one if `product_generation` is False.
        Default value is None.
    resampling_method : str, optional
        Resampling method used for gridded co-location (a `rasterio.enums.Resampling` name). Default is `nearest`.
    spatial_resolution_km : float, optional
        Reference-grid cell size (km) for swath co-location; the pixel-association search radius is
        `spatial_resolution_km * sqrt(2) / 2`. Default is 25.
    variables_to_std : list[str] | None, optional
        Substrings (matched case-insensitively) of the averaged swath variables for which the standard
        deviation over the radius is added as `<var>_std` (e.g. `["nrcs", "nesz"]`). None or empty means
        no standard deviation is computed. Default is None.
    config : str | None, optional
        Path to configuration file to use. If not provided, the one located in ~/coloc_sat/localconfig.yaml will
        be used if it exists, else the config.yml of this package is used.
    mission_products_folder : str | None, optional
        Optional folder path where to search for the mission products. If not provided, the script will use the value specified in the config file. Format example: /path/%Y/%(dayOfYear)/*%Y%m%d_%H%M*.nc
    mission_l2_products_folder : str | None, optional
        Optional folder path where to search for the mission L2 products. If not provided, the script will use the value specified in the config file. Format example: /path/%Y/%(dayOfYear)/*%Y%m%d_%H%M*.nc
    listing_filter : str | None, optional
        Path to a listing containing path to files. This filters the other files it is possible to co-locate with. Default is None.
    """

    def __init__(
        self,
        product1_id,
        destination_folder="/tmp",
        delta_time=60,
        minimal_area=1600,
        listing=False,
        product_generation=True,
        **kwargs,
    ):
        config_path = kwargs.get("config", None)
        if config_path is not None:
            set_config(config_path)

        # Define descriptive attributes
        self.level = kwargs.get("level", None)
        self.ds_name = kwargs.get("ds_name", None)
        self.input_ds = kwargs.get("input_ds", None)

        # Listing filter to restrict the files considered for co-location.
        # Used in self.get_all_comparison_files
        listing_filter = (
            Path(kwargs["listing_filter"]) if "listing_filter" in kwargs else None
        )
        # self.listing_filter_line can be None.
        self.listing_filter_lines = read_listing_lines(listing_filter)

        # Load config, to add overrides given as input args.
        config_data = load_config()

        # Add the mission products folder to the config if it is given as an argument.
        # It will be used in the function `self.get_comparison_files` to search for the products to compare with.
        mission_products_folder = kwargs.get("mission_products_folder", None)
        if mission_products_folder is not None:
            if config_data["paths"] is None:
                config_data["paths"] = {}
            config_data["paths"][self.ds_name] = [mission_products_folder]

        mission_l2_products_folder = kwargs.get("mission_l2_products_folder", None)
        if mission_l2_products_folder is not None:
            config_data["paths"] = config_data.get("paths") or {}
            config_data["paths"].setdefault(self.ds_name, {})["L2"] = [
                mission_l2_products_folder
            ]

        # Edit the config with the new paths if they are given as arguments.
        edit_config(config_data)

        self._product_generation = product_generation
        self._listing = listing
        self.product1_id = product1_id

        footprint1 = kwargs.get("footprint1", None)
        self.product1 = call_meta_class(
            self.product1_id,
            product_generation=self._product_generation,
            footprint=footprint1,
        )
        self.product2_id = kwargs.get("product2_id", None)

        self.footprint1 = footprint1
        self.footprints_other = []
        if (
            "footprint2" in kwargs
            and kwargs["footprint2"] is not None
            and self.product2_id is not None
        ):
            self.footprints_other = [kwargs["footprint2"]]
        elif (
            "footprint2" in kwargs
            and kwargs["footprint2"] is not None
            and self.product2_id is None
        ):
            raise ValueError(
                "footprint2 is given but not product2_id. Both or none is expected."
            )

        if self.product2_id is not None:
            self.product2 = call_meta_class(
                self.product2_id,
                product_generation=self._product_generation,
                footprint=kwargs.get("footprint2", None),
            )
        else:
            self.product2 = None
        self.delta_time = delta_time
        self._minimal_area = minimal_area
        self.resampling_method = kwargs.get("resampling_method", "nearest")
        spatial_resolution_km = kwargs.get("spatial_resolution_km")
        self.spatial_resolution_km = (
            25 if spatial_resolution_km is None else spatial_resolution_km
        )
        variables_to_std = kwargs.get("variables_to_std")
        self.variables_to_std = (
            [] if variables_to_std is None else list(variables_to_std)
        )
        self.delta_time_np = np.timedelta64(delta_time, "m")
        self.destination_folder = destination_folder
        self._listing_filename = kwargs.get("listing_filename", None)
        self._colocation_filename = kwargs.get("colocation_filename", None)
        # define other attributes
        self.comparison_files = self.get_comparison_files
        self.intersections = None
        self.colocated_files = None
        self.fill_intersections()
        self.fill_colocated_files()

    @property
    def minimal_area(self):
        """
        Get minimal intersection area restricted for a valid co-location. Expressed in square kilometers.

        Returns
        -------
        int
            Minimal area intersection in square kilometers
        """
        if isinstance(self._minimal_area, int):
            return self._minimal_area
        elif isinstance(self._minimal_area, str):
            if self._minimal_area.endswith("km2"):
                return int(self._minimal_area.replace("km2", ""))
            elif self._minimal_area.endswith("m2"):
                return int(self._minimal_area.replace("m2", "")) * 1e6
            else:
                raise ValueError(
                    "minimal_area expressed as a string in argument must end by km2 or m2"
                )
        else:
            raise TypeError(
                "minimal_area expressed as an argument must be a string or an integer. Please refer to "
                + "the documentation"
            )

    @property
    def compare2products(self):
        """
        Know if the comparison is between 2 products or not

        Returns
        -------
        bool
            True if the comparison is between 2 products
        """
        if (self.product2 is not None) and (self.ds_name is None):
            return True
        elif (self.product2 is None) and (self.ds_name is None):
            raise self.UnknownOptionError(
                "The option hasn't been recognized. Please look at the doc string in the "
                + "code source of the `GenerateColoc` class. A value must be given to the +"
                "argument `product2` or to `ds_name`."
            )
        elif (self.product2 is not None) and (self.ds_name is not None):
            raise self.UnknownOptionError(
                "The option hasn't been recognized. Please look at the doc string in the "
                + "code source of the `GenerateColoc` class. A value must be given to the +"
                "argument `product2` or to `ds_name`; NOT BOTH."
            )
        else:
            return False

    @property
    def listing(self):
        """
        Know if a listing must be created

        Returns
        -------
        bool
            True if a listing must be created
        """
        return self._listing

    def product_generation(self, intersection):
        """
        Know if a co-location product must be created

        Returns
        -------
        bool
            True if a co-location product must be created
        """
        meta1 = intersection.meta1
        meta2 = intersection.meta2
        generation_bool = self._product_generation
        if isinstance(meta1, GetSarMeta):
            if meta1.is_safe:
                generation_bool = False
        if isinstance(meta2, GetSarMeta):
            if meta2.is_safe:
                generation_bool = False
        return generation_bool

    def listing_filename(self, intersection):
        """
        Get the filename of the listing file that must be created

        Parameters
        ----------
        intersection: sar_coloc.ProductIntersection
            intersection between 2 products

        Returns
        -------
        str
            Filename of the listing file that must be created
        """
        if self._listing_filename is not None:
            return self._listing_filename
        else:
            meta1_name = extract_name_from_meta_class(intersection.meta1).upper()
            meta2_name = extract_name_from_meta_class(intersection.meta2).upper()
            return f"listing_coloc_{meta1_name}_{meta2_name}_{self.delta_time}.txt"

    def colocation_filename(self, intersection):
        """
        Get the filename of the co-location product that must be created

        Parameters
        ----------
        intersection: sar_coloc.ProductIntersection
            intersection between 2 products

        Returns
        -------
        str
            Filename of the co-location product that must be created
        """
        if self._colocation_filename is not None:
            return self._colocation_filename
        else:
            name1 = intersection.meta1.product_name.split(".")[0]
            name2 = intersection.meta2.product_name.split(".")[0]
            return f"sat_coloc_{name1}__{name2}.nc"

    @property
    def product1_start_date(self):
        """
        Get start date of the product1 considering the delta time

        Returns
        -------
        numpy.datetime64
            Start date of the product1 considering the delta time
        """
        return self.product1.start_date - self.delta_time_np

    @property
    def product1_stop_date(self):
        """
        Get stop date of the product1 considering the delta time

        Returns
        -------
        numpy.datetime64
            stop date of the product1 considering the delta time
        """
        return self.product1.stop_date + self.delta_time_np

    @property
    def get_comparison_files(self):
        """
        Get all the files from the specified database that match with the start and stop dates

        Returns
        -------
        list | None
            Comparison files.
        """
        if self.compare2products:
            return [self.product2_id]
        else:
            all_comparison_files = get_all_comparison_files(
                pd.to_datetime(self.product1_start_date),
                pd.to_datetime(self.product1_stop_date),
                ds_name=self.ds_name,
                input_ds=self.input_ds,
                level=self.level,
            )
            product1_path = os.path.realpath(os.path.abspath(self.product1_id))
            all_comparison_files = [
                comparison_file
                for comparison_file in all_comparison_files
                if os.path.realpath(os.path.abspath(comparison_file)) != product1_path
            ]
            logger.info(
                f"Found {len(all_comparison_files)} file candidates for coloc based on dates in filenames."
            )
            # if listing filter has been provided, filter
            if self.listing_filter_lines is not None:
                all_comparison_files = [
                    f
                    for f in all_comparison_files
                    if Path(f).resolve() in self.listing_filter_lines
                ]
                logger.info(
                    f"After applying listing filter, {len(all_comparison_files)} file candidates remain."
                )
            str_allcomp_files = "\n".join(all_comparison_files)
            logger.debug(f"File list : {str_allcomp_files}")
            return all_comparison_files

    def fill_intersections(self):
        """
        Fill a dictionary as `self.intersections` with intersections (`sar_coloc.ProductIntersection`) between
        `self.product1_id` and products that are in `self.comparison_files`. If no products are in
        `self.comparison_files`, so `self.intersections` remains with None value.
        """
        _intersections = {}
        if len(self.footprints_other) != len(self.comparison_files):
            fp = [None for _ in self.comparison_files]
        else:
            fp = self.footprints_other
        for i in range(len(self.comparison_files)):
            try:
                file = self.comparison_files[i]
                opened_file = call_meta_class(
                    file, product_generation=self._product_generation, footprint=fp[i]
                )
                intersecter = ProductIntersection(
                    self.product1,
                    opened_file,
                    delta_time=self.delta_time,
                    minimal_area=self.minimal_area,
                    resampling_method=self.resampling_method,
                    spatial_resolution_km=self.spatial_resolution_km,
                    variables_to_std=self.variables_to_std,
                    product_generation=self._product_generation,
                )
                _intersections[file] = intersecter
            except FileNotFoundError:
                pass
        if len(list(_intersections.keys())) > 0:
            logger.debug(f"Found {len(list(_intersections.keys()))} intersections.")
            logger.debug(
                f"Found intersections for file(s): {', '.join(list(_intersections.keys()))}"
            )
            self.intersections = _intersections

    def fill_colocated_files(self):
        """
        Fill a dictionary as `self.colocated_files` with file paths of products from `self.comparison_files` that can be
        colocated with `self.product1_id`. If no products are in `self.comparison_files`, so `self.colocated_files`
        remains with None value.
        """
        if self.intersections is not None:
            _colocated_files = []
            for filename, intersection in self.intersections.items():
                if intersection.has_intersection:
                    _colocated_files.append(filename)
            if len(_colocated_files) > 0:
                self.colocated_files = _colocated_files

    @property
    def has_coloc(self):
        """
        Know if the product `self.product1_id` has co-located products in `self.comparison_files`

        Returns
        -------
        bool
            True if the product has co-located products
        """
        if self.colocated_files is None:
            return False
        else:
            return True

    class UnknownOptionError(Exception):
        """
        Used to raise errors concerning the 2 arguments subsets given in input of the class `GenerateColoc`
        """

        pass

    def save_results(self):
        """
        Save the result listing as a text file, and / or the resulting co-location product as a netcdf file.
        The creation depends on the value of the attributes `self.colocated_files` and
        `self.product_generation(intersection)` for a specific intersection. Paths where files are written is specified
        in `self.listing_filename(intersection)` and `self.product_generation(intersection)`.

        Returns
        -------
        int
            0: at least one product written (or a listing-only run).
            20: no coloc found at all.
            21: coloc candidates existed but no product was written (all had a
            zero-area common zone).
        """
        written = 0
        skipped_zero_area = 0
        if self.colocated_files:
            for colocated_file in self.colocated_files:
                intersection = self.intersections[colocated_file]
                if self.listing:
                    listing_path = os.path.join(
                        self.destination_folder, self.listing_filename(intersection)
                    )
                    # Create the destination directory if it doesn't exist
                    if not os.path.exists(self.destination_folder):
                        os.makedirs(self.destination_folder)
                    line = f"{self.product1.product_path}:{colocated_file}\n"
                    reversed_line = f"{colocated_file}:{self.product1.product_path}\n"
                    # only write the 2 co-located product if the co-location doesn't exist in the listing file
                    if os.path.exists(listing_path):
                        with open(listing_path, "r") as listing_file:
                            existing_lines = listing_file.readlines()
                    else:
                        # if the listing file doesn't exist, so there are no existing lines
                        existing_lines = []
                    if (line not in existing_lines) and (
                        reversed_line not in existing_lines
                    ):
                        with open(listing_path, "a") as listing_file:
                            listing_file.write(line)
                        logger.info(
                            f"A co-located product have been added in the listing file "
                            + f"{listing_path}"
                        )
                    else:
                        logger.info(
                            "A co-located product already exists in the listing file "
                            + f"{listing_path}"
                        )

                if self.product_generation(intersection):
                    colocation_product_path = os.path.join(
                        self.destination_folder, self.colocation_filename(intersection)
                    )
                    # Create the destination directory if it doesn't exist
                    if not os.path.exists(self.destination_folder):
                        os.makedirs(self.destination_folder)
                    coloc_ds = intersection.coloc_product_datasets
                    if not _has_common_area(coloc_ds):
                        # The footprints only touch (point / edge): there is no common
                        # zone to compare, so no co-location product is written.
                        skipped_zero_area += 1
                        logger.warning(
                            "No co-located product written for "
                            f"{colocation_product_path}: common zone has no area "
                            f"(polygon_common_zone="
                            f"{coloc_ds.attrs.get('polygon_common_zone')!r}, "
                            f"area_intersection="
                            f"{coloc_ds.attrs.get('area_intersection')!r})"
                        )
                        continue
                    coloc_ds.to_netcdf(colocation_product_path)
                    written += 1
                    logger.info(
                        f"A co-located product have been created: {colocation_product_path}"
                    )
        else:
            logger.info(
                "No coloc file has been produced, probably because no coloc has been found."
            )
            return 20
        if written == 0 and skipped_zero_area > 0:
            logger.warning(
                "No co-location product written: all candidates had a zero-area common zone."
            )
            return 21
        return 0
