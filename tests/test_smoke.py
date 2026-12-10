def test_package_imports() -> None:
    import invoice_agent

    assert invoice_agent.__name__ == "invoice_agent"
