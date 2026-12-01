.PHONY: help test run-local build deploy logs reports trigger-oom trigger-crashloop clean

IMAGE_NAME ?= k8s-first-responder:latest
NAMESPACE  ?= first-responder

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

test: ## Run unit tests locally
	python3 -m unittest discover -s tests -v

run-local: ## Run the operator locally against current kubeconfig
	python3 -m src.main

build: ## Build container image inside Minikube's Docker daemon
	eval $$(minikube docker-env) && docker build -t $(IMAGE_NAME) .

deploy: ## Apply namespace, RBAC, ConfigMap, and hardened Deployment
	kubectl apply -f k8s/namespace.yaml
	kubectl apply -f k8s/rbac.yaml -f k8s/configmap.yaml -f k8s/deployment.yaml
	kubectl -n $(NAMESPACE) rollout status deployment/first-responder

logs: ## Tail operator logs in-cluster
	kubectl -n $(NAMESPACE) logs -f deployment/first-responder

reports: ## List incident reports written inside the operator pod
	kubectl -n $(NAMESPACE) exec deployment/first-responder -- sh -c 'ls -la /tmp/incidents 2>/dev/null || echo "No incident reports yet."'

trigger-oom: ## Deploy a pod that deliberately triggers OOMKilled
	kubectl apply -f demos/oom-pod.yaml

trigger-crashloop: ## Deploy a pod that deliberately triggers CrashLoopBackOff
	kubectl apply -f demos/crashloop-pod.yaml

clean: ## Remove demo pods and operator resources from the cluster
	kubectl delete -f demos/oom-pod.yaml --ignore-not-found
	kubectl delete -f demos/crashloop-pod.yaml --ignore-not-found
	kubectl delete -f k8s/deployment.yaml --ignore-not-found
	kubectl delete -f k8s/configmap.yaml --ignore-not-found
	kubectl delete -f k8s/rbac.yaml --ignore-not-found
	kubectl delete -f k8s/namespace.yaml --ignore-not-found
