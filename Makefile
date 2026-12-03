.DEFAULT_GOAL := infra

.PHONY: infra up apply

infra: apply

up:
	vagrant up --provision

apply: up
	vagrant ssh -c 'kubectl apply -f /vagrant/k8s/namespaces/namespaces.yaml && kubectl apply -R -f /vagrant/k8s/application && kubectl apply -k /vagrant/k8s/observability && kubectl apply -R -f /vagrant/k8s/ingress'
