import unittest

from pydantic import BaseModel, Field

from mcp_integration.schema_validation import (
    schema_properties,
    validate_country_code,
    validate_tool_arguments,
)


class FlightArgs(BaseModel):
    origin: str
    destination: str


class AliasedArgs(BaseModel):
    text_search: str = Field(alias="textSearch")


class MCPSchemaValidationTests(unittest.TestCase):
    def test_pydantic_mcp_schema(self):
        result = validate_tool_arguments(
            FlightArgs, {"origin": "BOM", "destination": "GOI"}
        )
        self.assertEqual(result["origin"], "BOM")

    def test_pydantic_aliases_are_passed_using_provider_field_names(self):
        result = validate_tool_arguments(
            AliasedArgs, {"textSearch": "Paris culture"}
        )
        self.assertEqual(result, {"textSearch": "Paris culture"})

    def test_json_schema_mcp_schema_accepts_required_arguments(self):
        schema = {
            "type": "object",
            "properties": {
                "origin": {"type": "string"},
                "destination": {"type": "string"},
            },
            "required": ["origin", "destination"],
        }
        result = validate_tool_arguments(
            schema, {"origin": "BOM", "destination": "GOI"}
        )
        self.assertEqual(result["destination"], "GOI")

    def test_json_schema_mcp_schema_rejects_missing_argument(self):
        schema = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
        with self.assertRaises(ValueError):
            validate_tool_arguments(schema, {})

    def test_rejects_wrong_json_schema_type(self):
        schema = {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
        }
        with self.assertRaises(ValueError):
            validate_tool_arguments(schema, {"limit": "one"})

    def test_nuitee_hotel_schema_supports_place_id_not_city_name(self):
        schema = {
            "type": "object",
            "properties": {
                "placeId": {"type": "string"},
                "latitude": {"type": "number"},
                "longitude": {"type": "number"},
                "limit": {"type": "integer"},
            },
        }
        properties = schema_properties(schema)
        self.assertIn("placeId", properties)
        self.assertNotIn("cityName", properties)
        result = validate_tool_arguments(
            schema, {"placeId": "geocoded-place", "limit": 1}
        )
        self.assertEqual(result["placeId"], "geocoded-place")

    def test_nuitee_city_search_arguments_validate(self):
        schema = {
            "type": "object",
            "properties": {
                "cityName": {"type": "string"},
                "countryCode": {"type": "string", "pattern": "^[A-Z]{2}$"},
                "limit": {"type": "integer"},
            },
            "required": ["cityName", "countryCode"],
        }
        arguments = {"cityName": "Moscow", "countryCode": "RU", "limit": 10}
        self.assertEqual(validate_country_code(arguments["countryCode"]), "RU")
        self.assertEqual(validate_tool_arguments(schema, arguments), arguments)

    def test_invalid_country_code_is_rejected(self):
        for invalid in ("rus", "ru", "R1", " Russia "):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    validate_country_code(invalid)
