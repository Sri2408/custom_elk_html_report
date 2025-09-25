from elasticsearch import Elasticsearch
from datetime import datetime
import pytz

# === Configuration ===
es_address = "https://sample.XXXXXX.net:443/es"  # Provided ES address
es_index = "logz-e2e-automated-testing-"  # Provided index name
username = "e2e_automated_testing_results"  # Replace with your ES username
password = "cJBujkhdfsjkhdjfhsjhjh"  # Replace with your ES password

# === Connect to Elasticsearch ===
es = Elasticsearch(
    [es_address],
    basic_auth=(username, password),
    verify_certs=False  # Set to True if using HTTPS with certs
)

# === Customized test log data ===
# Customized log data sender function
def send_custom_log(test_name, status, duration_seconds, environment, executed_by):
    session_start_time = datetime.now(pytz.utc)
    doc = {
        "test_name": test_name,
        "status": status,
        "duration_seconds": duration_seconds,
        "environment": environment,
        "executed_by": executed_by,
        "session_start_time": session_start_time.isoformat(),
    }
    # Push data to ELK
    try:
        response = es.index(index=es_index, document=doc)
        response_code = response.get('status', 201)  # 201 is default for successful index
        response_body = response
        # Print request/response info
        print(f"Document indexed successfully: {response['_id']}")
        print(f"Index: {es_index}")
        print(f"Document ID: {response['_id']}")
        print(f"Request Body: {doc}")
        print(f"Response Code: {response_code}")
        print(f"Response Body: {response_body}")
    except Exception as e:
        print(f"Error pushing data to Elasticsearch: {e}")

# Example usage
if __name__ == "__main__":
    send_custom_log(
        test_name="test_verify_user_can_login",
        status="passed",
        duration_seconds=2.34,
        environment="QA",
        executed_by="automation_user"
    )
