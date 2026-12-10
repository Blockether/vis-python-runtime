# SDK development

The package name is `vis-agent`. The import name is `blockether.vis`.

1. Get the Vis contract and test inputs: `python3 sdk/vis_source.py target/vis-sdk-inputs`.
2. Install the SDK and the test tools: `uv pip install ./sdk pytest ruff pyright`.
3. Run `python -m pytest sdk/tests`.

Maintain the view builders in `src/blockether/vis/_ui_generated.py`. Keep their test rows
and source plans in `src/blockether/vis/_builders.json`.
To regenerate the wire types, run `python sdk/tests/test_contracts.py` with the SDK installed.

`VIS_SDK_TEST_INPUTS` can select another Vis checkout for integration tests.
It does not change the contract revision that goes into the wheel.
`VIS_TEST_LOCAL_COMMAND` can select a built Vis engine for the live tests.
