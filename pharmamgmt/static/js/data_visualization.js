(function () {
    'use strict';

    const page = document.getElementById('visualizationPage');
    if (!page) return;

    const datasets = JSON.parse(document.getElementById('visualization-datasets').textContent);
    const chartTypes = JSON.parse(document.getElementById('visualization-chart-options').textContent);
    const selectedDatasets = new Set();
    const selectedCharts = new Set();
    const selectedProducts = new Set();
    const productLabels = new Map();
    const palette = [
        '#3867d6', '#18a78c', '#ed8b35', '#8d63d8', '#e15670',
        '#18a7bd', '#799a36', '#d2a12b', '#60758f', '#b25d91'
    ];

    const chartPanel = document.getElementById('chartTypeOptions');
    const datasetPanel = document.getElementById('datasetOptions');
    const productFilterField = document.getElementById('productFilterField');
    const productPanel = document.getElementById('productFilterOptions');
    const chartTrigger = document.getElementById('chartTypeTrigger');
    const datasetTrigger = document.getElementById('datasetTrigger');
    const productTrigger = document.getElementById('productFilterTrigger');
    const chartGrid = document.getElementById('visualizationChartGrid');
    const chartTabs = document.getElementById('chartStyleTabs');
    const statusBox = document.getElementById('visualizationStatus');
    const results = document.getElementById('visualizationResults');
    const generateButton = document.getElementById('generateVisualization');
    const dateFrom = document.getElementById('visualizationFromDate');
    const dateTo = document.getElementById('visualizationToDate');
    const exportCsvButton = document.getElementById('exportCsvButton');
    const resetViewButton = document.getElementById('resetViewButton');
    const defaultFromDate = dateFrom.value;
    const defaultToDate = dateTo.value;
    const formatter = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
    let responseData = null;
    let activeChart = null;
    let activeComparisonKey = null;
    let isLoading = false;
    let productSearchTimer = null;
    let productSearchRequest = 0;

    const smartViews = {
        sales: {
            datasets: ['sales', 'sales_returns', 'customer_sales', 'customer_receipts', 'customer_refunds', 'customer_advances', 'customer_advance_applied', 'customer_credit_applied'],
            charts: ['line', 'bar_column', 'area']
        },
        supplier: {
            datasets: ['purchases', 'purchase_returns', 'supplier_purchases', 'supplier_payments', 'supplier_refunds', 'supplier_advances', 'supplier_advance_applied', 'supplier_credit_applied', 'supplier_outstanding'],
            charts: ['line', 'bar_column', 'waterfall']
        },
        inventory: {
            datasets: ['inventory_units_category', 'inventory_value_category', 'low_stock', 'expired_stock', 'expiring_stock'],
            charts: ['bar_column', 'treemap', 'heatmap']
        },
        products: {
            datasets: [
                'product_purchases', 'product_sales', 'purchase_return_products', 'sales_return_products',
                'product_purchase_units', 'product_sales_units',
                'purchase_return_product_units', 'sales_return_product_units',
                'inventory_units_product', 'inventory_value_product'
            ],
            charts: ['bar_column', 'treemap', 'heatmap']
        },
        cashflow: {
            datasets: ['supplier_payments', 'customer_receipts', 'supplier_refunds', 'customer_refunds', 'supplier_advances', 'customer_advances', 'supplier_advance_applied', 'customer_advance_applied', 'supplier_advance_balance', 'customer_advance_balance', 'contra_entries'],
            charts: ['line', 'bar_column', 'waterfall']
        }
    };

    function optionElement(item, groupName) {
        const label = document.createElement('label');
        label.className = 'visualization-picker-option';
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.value = item.id;
        const selected = groupName === 'datasets'
            ? selectedDatasets
            : groupName === 'products'
                ? selectedProducts
                : selectedCharts;
        checkbox.checked = selected.has(item.id);
        const text = document.createElement('span');
        text.textContent = item.label;
        label.append(checkbox, text);
        return label;
    }

    function buildPickers() {
        const groups = new Map();
        datasets.forEach(function (item) {
            if (!groups.has(item.group)) groups.set(item.group, []);
            groups.get(item.group).push(item);
        });
        groups.forEach(function (items, title) {
            const group = document.createElement('div');
            group.className = 'visualization-picker-group';
            const heading = document.createElement('div');
            heading.className = 'visualization-picker-group-title';
            heading.textContent = title;
            group.appendChild(heading);
            items.forEach(function (item) {
                group.appendChild(optionElement(item, 'datasets'));
            });
            datasetPanel.appendChild(group);
        });
        chartTypes.forEach(function (item) {
            chartPanel.appendChild(optionElement(item, 'charts'));
        });
        addPickerTools(chartPanel, 'charts');
        addPickerTools(datasetPanel, 'datasets');
        addPickerTools(productPanel, 'products');
        const productStatus = document.createElement('p');
        productStatus.className = 'visualization-product-picker-status';
        productStatus.textContent = 'Search by product name or company (type at least 2 characters).';
        productStatus.setAttribute('aria-live', 'polite');
        productPanel.appendChild(productStatus);
        updateSelectionSummary();
    }

    function addPickerTools(panelElement, pickerType) {
        const tools = document.createElement('div');
        tools.className = 'visualization-picker-tools';
        const search = document.createElement('input');
        search.type = 'search';
        search.className = 'visualization-picker-search';
        search.placeholder = pickerType === 'datasets'
            ? 'Find a data source…'
            : pickerType === 'products'
                ? 'Search product name or company…'
                : 'Find a chart style…';
        search.setAttribute('aria-label', search.placeholder);
        const actions = document.createElement('div');
        actions.className = 'visualization-picker-actions';
        const actionItems = pickerType === 'products'
            ? [{ action: 'clear', label: 'Clear selected' }]
            : [
                { action: 'all', label: 'Select all' },
                { action: 'clear', label: 'Clear' }
            ];
        actionItems.forEach(function (item) {
            const button = document.createElement('button');
            button.type = 'button';
            button.dataset.pickerAction = item.action;
            button.textContent = item.label;
            actions.appendChild(button);
        });
        tools.append(search, actions);
        panelElement.prepend(tools);
    }

    function selectedLabels(options, selected) {
        return options.filter(function (option) {
            return selected.has(option.id);
        }).map(function (option) {
            return option.label;
        });
    }

    function updateSelectionSummary() {
        const chartLabels = selectedLabels(chartTypes, selectedCharts);
        const dataLabels = selectedLabels(datasets, selectedDatasets);
        chartTrigger.querySelector('.picker-trigger-text').textContent = chartLabels.length
            ? chartLabels.length + ' chart style' + (chartLabels.length === 1 ? '' : 's') + ' selected'
            : 'Choose chart styles';
        datasetTrigger.querySelector('.picker-trigger-text').textContent = dataLabels.length
            ? dataLabels.length + ' data source' + (dataLabels.length === 1 ? '' : 's') + ' selected'
            : 'Choose data sources';
        const hasProductDataset = datasets.some(function (item) {
            return item.product_filter && selectedDatasets.has(item.id);
        });
        productFilterField.hidden = !hasProductDataset;
        if (!hasProductDataset && selectedProducts.size) {
            selectedProducts.clear();
            productPanel.querySelectorAll('input[type="checkbox"]').forEach(function (checkbox) {
                checkbox.checked = false;
            });
        }
        productTrigger.querySelector('.picker-trigger-text').textContent = selectedProducts.size
            ? selectedProducts.size + ' product' + (selectedProducts.size === 1 ? '' : 's') + ' selected'
            : 'Search and choose products';
        const sourcePreview = dataLabels.slice(0, 2).join(', ');
        const extraCount = dataLabels.length > 2 ? ' +' + (dataLabels.length - 2) : '';
        document.getElementById('selectionSummary').textContent =
            chartLabels.length + ' chart style' + (chartLabels.length === 1 ? '' : 's')
            + ' · ' + dataLabels.length + ' data source' + (dataLabels.length === 1 ? '' : 's')
            + (sourcePreview ? ' · ' + sourcePreview + extraCount : '')
            + (selectedProducts.size ? ' · ' + selectedProducts.size + ' product' + (selectedProducts.size === 1 ? '' : 's') : '')
            + (chartLabels.length && dataLabels.length
                ? ' · Ready to generate'
                : ' · Select a chart style and business data to begin');
        generateButton.disabled = isLoading || !chartLabels.length || !dataLabels.length;
    }

    function closePickers(except) {
        document.querySelectorAll('.visualization-multiselect').forEach(function (picker) {
            if (picker === except) return;
            const button = picker.querySelector('.visualization-picker-trigger');
            const panelElement = picker.querySelector('.visualization-picker-panel');
            button.setAttribute('aria-expanded', 'false');
            panelElement.hidden = true;
        });
    }

    function renderProductOptions(products, emptyMessage) {
        productPanel.querySelectorAll('.visualization-picker-option').forEach(function (option) {
            option.remove();
        });
        const options = new Map();
        products.forEach(function (product) {
            const id = String(product.id);
            productLabels.set(id, product.label);
            options.set(id, { id: id, label: product.label });
        });
        selectedProducts.forEach(function (id) {
            if (!options.has(id) && productLabels.has(id)) {
                options.set(id, { id: id, label: productLabels.get(id) });
            }
        });
        options.forEach(function (product) {
            productPanel.appendChild(optionElement(product, 'products'));
        });
        const status = productPanel.querySelector('.visualization-product-picker-status');
        status.hidden = options.size > 0;
        status.classList.remove('error');
        status.textContent = options.size ? '' : emptyMessage;
    }

    async function searchProductOptions(query) {
        const currentRequest = ++productSearchRequest;
        if (query.length < 2) {
            renderProductOptions([], 'Search by product name or company (type at least 2 characters).');
            return;
        }
        const status = productPanel.querySelector('.visualization-product-picker-status');
        renderProductOptions([], 'Searching products…');
        status.hidden = false;
        status.classList.remove('error');
        status.textContent = 'Searching products…';
        try {
            const url = productFilterField.dataset.productsUrl
                + '?q=' + encodeURIComponent(query);
            const response = await fetch(url, { headers: { Accept: 'application/json' } });
            const result = await response.json();
            if (!response.ok || !result.success) {
                throw new Error(result.error || 'Unable to search products.');
            }
            if (currentRequest !== productSearchRequest) return;
            renderProductOptions(result.products, 'No matching products found.');
        } catch (error) {
            if (currentRequest !== productSearchRequest) return;
            status.hidden = false;
            status.textContent = error.message || 'Unable to search products.';
            status.classList.add('error');
        }
    }

    function bindPicker(picker) {
        const button = picker.querySelector('.visualization-picker-trigger');
        const panelElement = picker.querySelector('.visualization-picker-panel');
        button.addEventListener('click', function () {
            const open = button.getAttribute('aria-expanded') === 'true';
            closePickers(picker);
            button.setAttribute('aria-expanded', String(!open));
            panelElement.hidden = open;
            if (!open && picker.dataset.picker === 'products') {
                const search = panelElement.querySelector('.visualization-picker-search');
                window.requestAnimationFrame(function () { search.focus(); });
            }
        });
        panelElement.addEventListener('change', function (event) {
            const checkbox = event.target;
            if (checkbox.type !== 'checkbox') return;
            const selected = picker.dataset.picker === 'datasets'
                ? selectedDatasets
                : picker.dataset.picker === 'products'
                    ? selectedProducts
                    : selectedCharts;
            if (checkbox.checked) selected.add(checkbox.value);
            else selected.delete(checkbox.value);
            updateSelectionSummary();
            document.querySelectorAll('[data-smart-view]').forEach(function (button) {
                button.classList.remove('active');
                button.setAttribute('aria-pressed', 'false');
            });
            markStale();
        });
        panelElement.addEventListener('input', function (event) {
            if (!event.target.classList.contains('visualization-picker-search')) return;
            if (picker.dataset.picker === 'products') {
                const searchInput = event.target;
                window.clearTimeout(productSearchTimer);
                productSearchTimer = window.setTimeout(function () {
                    searchProductOptions(searchInput.value.trim());
                }, 250);
                return;
            }
            const query = event.target.value.trim().toLocaleLowerCase();
            panelElement.querySelectorAll('.visualization-picker-option').forEach(function (option) {
                option.hidden = !option.textContent.toLocaleLowerCase().includes(query);
            });
            panelElement.querySelectorAll('.visualization-picker-group').forEach(function (group) {
                group.hidden = !group.querySelector('.visualization-picker-option:not([hidden])');
            });
        });
        panelElement.addEventListener('click', function (event) {
            const button = event.target.closest('[data-picker-action]');
            if (!button) return;
            const selected = picker.dataset.picker === 'datasets'
                ? selectedDatasets
                : picker.dataset.picker === 'products'
                    ? selectedProducts
                    : selectedCharts;
            if (picker.dataset.picker === 'products') {
                selected.clear();
                panelElement.querySelectorAll('input[type="checkbox"]').forEach(function (checkbox) {
                    checkbox.checked = false;
                });
                updateSelectionSummary();
                markStale();
                return;
            }
            panelElement.querySelectorAll('input[type="checkbox"]').forEach(function (checkbox) {
                const checked = button.dataset.pickerAction === 'all';
                checkbox.checked = checked;
                if (checked) selected.add(checkbox.value);
                else selected.delete(checkbox.value);
            });
            updateSelectionSummary();
            document.querySelectorAll('[data-smart-view]').forEach(function (smartView) {
                smartView.classList.remove('active');
            });
            markStale();
        });
    }

    function formatMetric(value, unit) {
        if (unit === '₹') return '₹' + formatter.format(value || 0);
        if (unit === 'Units') return formatter.format(value || 0) + ' units';
        return formatter.format(value || 0);
    }

    function showStatus(message, isError, isLoading) {
        statusBox.querySelector('.status-message').textContent = message;
        statusBox.classList.toggle('error', Boolean(isError));
        statusBox.classList.toggle('loading', Boolean(isLoading));
        statusBox.hidden = !message;
    }

    function markStale() {
        if (!responseData) return;
        exportCsvButton.disabled = true;
        showStatus('Filters changed. Generate the dashboard to refresh the results.', false);
    }

    function showEmptyChart(container, message) {
        container.className = 'visualization-no-data';
        container.innerHTML = '';
        const content = document.createElement('div');
        const icon = document.createElement('i');
        icon.className = 'fas fa-chart-simple';
        const text = document.createElement('span');
        text.textContent = message;
        content.append(icon, text);
        container.appendChild(content);
    }

    function dataHasValues(dataset) {
        return dataset.labels.length > 0 && dataset.values.some(function (value) {
            return Number.isFinite(value) && value !== 0;
        });
    }

    function baseLayout(dataset, extras) {
        return Object.assign({
            autosize: true,
            paper_bgcolor: 'rgba(255,255,255,0)',
            plot_bgcolor: 'rgba(255,255,255,0)',
            margin: { l: 58, r: 24, t: 24, b: 62 },
            font: { family: 'Inter, Arial, sans-serif', color: '#596b83', size: 11 },
            xaxis: {
                automargin: true,
                gridcolor: '#edf1f6',
                zerolinecolor: '#dce4ef',
                tickfont: { size: 10 }
            },
            yaxis: {
                automargin: true,
                gridcolor: '#edf1f6',
                zerolinecolor: '#dce4ef',
                tickfont: { size: 10 },
                title: { text: dataset.unit, font: { size: 10 } }
            },
            showlegend: false
        }, extras || {});
    }

    function renderIndividualPlot(dataset, chartType, element) {
        if (chartType === 'stacked' && responseData.compatible.length < 2) {
            showEmptyChart(element, 'Select at least two matching monthly data sources to create a stacked comparison.');
            return;
        }
        if (!dataHasValues(dataset)) {
            showEmptyChart(element, 'No records for this selection and reporting period.');
            return;
        }
        if (['gantt', 'bullet', 'step', 'cumulative'].includes(chartType)
            && dataset.kind !== 'time') {
            showEmptyChart(element, 'This chart style requires monthly, time-based data.');
            return;
        }
        if (['pareto', 'funnel', 'sunburst'].includes(chartType)
            && dataset.kind !== 'category') {
            showEmptyChart(element, 'This chart style requires category-based data such as suppliers or products.');
            return;
        }
        if (chartType === 'stacked') {
            showEmptyChart(element, 'Stacked values are shown in the compatible trend comparison above.');
            return;
        }

        const values = dataset.values;
        const labels = dataset.labels;
        const color = palette[datasets.findIndex(function (item) {
            return item.id === dataset.id;
        }) % palette.length];
        let traces;
        let layout = baseLayout(dataset);

        if (chartType === 'bar_column') {
            const horizontal = dataset.kind === 'category';
            traces = [{
                type: 'bar',
                x: horizontal ? values : labels,
                y: horizontal ? labels : values,
                orientation: horizontal ? 'h' : 'v',
                marker: { color: color, borderRadius: 4 },
                hovertemplate: horizontal
                    ? '%{y}<br>' + dataset.unit + ' %{x:,.2f}<extra></extra>'
                    : '%{x}<br>' + dataset.unit + ' %{y:,.2f}<extra></extra>'
            }];
            layout = baseLayout(dataset, { bargap: 0.32 });
        } else if (chartType === 'line' || chartType === 'area' || chartType === 'step') {
            traces = [{
                type: 'scatter',
                mode: 'lines+markers',
                x: labels,
                y: values,
                line: { color: color, width: 3, shape: chartType === 'step' ? 'hv' : 'spline' },
                marker: { color: color, size: 7 },
                fill: chartType === 'area' ? 'tozeroy' : 'none',
                fillcolor: chartType === 'area' ? color + '24' : undefined,
                hovertemplate: '%{x}<br>' + dataset.unit + ' %{y:,.2f}<extra></extra>'
            }];
        } else if (chartType === 'cumulative') {
            let runningTotal = 0;
            const cumulativeValues = values.map(function (value) {
                runningTotal += value;
                return runningTotal;
            });
            traces = [{
                type: 'scatter',
                mode: 'lines+markers',
                x: labels,
                y: cumulativeValues,
                line: { color: color, width: 3, shape: 'spline' },
                marker: { color: color, size: 6 },
                fill: 'tozeroy',
                fillcolor: color + '20',
                hovertemplate: '%{x}<br>Running total: ' + dataset.unit + ' %{y:,.2f}<extra></extra>'
            }];
        } else if (chartType === 'radar') {
            traces = [{
                type: 'scatterpolar',
                r: values,
                theta: labels,
                fill: 'toself',
                fillcolor: color + '26',
                line: { color: color, width: 2 },
                marker: { color: color, size: 5 }
            }];
            layout = baseLayout(dataset, {
                polar: {
                    radialaxis: { visible: true, gridcolor: '#e8edf4' },
                    angularaxis: { gridcolor: '#e8edf4' }
                },
                margin: { l: 40, r: 40, t: 25, b: 25 }
            });
        } else if (chartType === 'waterfall') {
            traces = [{
                type: 'waterfall',
                x: labels,
                y: values,
                measure: values.map(function () { return 'relative'; }),
                increasing: { marker: { color: '#18a78c' } },
                decreasing: { marker: { color: '#e15670' } },
                connector: { line: { color: '#b7c3d2' } },
                hovertemplate: '%{x}<br>Change: ' + dataset.unit + ' %{y:,.2f}<extra></extra>'
            }];
        } else if (chartType === 'pie_donut') {
            traces = [{
                type: 'pie',
                labels: labels,
                values: values,
                hole: 0.48,
                sort: true,
                textinfo: 'label+percent',
                textposition: 'auto',
                marker: { colors: palette }
            }];
            layout = baseLayout(dataset, {
                showlegend: true,
                legend: { orientation: 'h', y: -0.15, font: { size: 10 } },
                margin: { l: 18, r: 18, t: 18, b: 35 }
            });
        } else if (chartType === 'treemap') {
            traces = [{
                type: 'treemap',
                labels: labels,
                parents: labels.map(function () { return ''; }),
                values: values,
                textinfo: 'label+value+percent parent',
                marker: { colors: values, colorscale: 'Blues', line: { width: 1, color: '#fff' } },
                hovertemplate: '%{label}<br>' + dataset.unit + ' %{value:,.2f}<extra></extra>'
            }];
            layout = baseLayout(dataset, { margin: { l: 8, r: 8, t: 8, b: 8 } });
        } else if (chartType === 'pareto') {
            const ranked = labels.map(function (label, index) {
                return { label: label, value: values[index] };
            }).sort(function (left, right) {
                return Math.abs(right.value) - Math.abs(left.value);
            });
            const contributionTotal = ranked.reduce(function (total, item) {
                return total + Math.abs(item.value);
            }, 0);
            let runningContribution = 0;
            const cumulativeShare = ranked.map(function (item) {
                runningContribution += Math.abs(item.value);
                return contributionTotal ? runningContribution * 100 / contributionTotal : 0;
            });
            const rankedLabels = ranked.map(function (item) { return item.label; });
            traces = [
                {
                    type: 'bar',
                    name: dataset.unit,
                    x: rankedLabels,
                    y: ranked.map(function (item) { return item.value; }),
                    marker: { color: color },
                    hovertemplate: '%{x}<br>' + dataset.unit + ' %{y:,.2f}<extra></extra>'
                },
                {
                    type: 'scatter',
                    name: 'Cumulative share',
                    x: rankedLabels,
                    y: cumulativeShare,
                    yaxis: 'y2',
                    mode: 'lines+markers',
                    line: { color: '#ed8b35', width: 2.5 },
                    marker: { size: 6 },
                    hovertemplate: '%{x}<br>Cumulative share %{y:.1f}%<extra></extra>'
                }
            ];
            layout = baseLayout(dataset, {
                showlegend: true,
                legend: { orientation: 'h', y: -0.25 },
                yaxis2: {
                    title: 'Cumulative share',
                    overlaying: 'y',
                    side: 'right',
                    range: [0, 100],
                    ticksuffix: '%',
                    gridcolor: 'rgba(0,0,0,0)'
                }
            });
        } else if (chartType === 'funnel') {
            if (values.some(function (value) { return value < 0; })) {
                showEmptyChart(element, 'Funnel charts require non-negative category values.');
                return;
            }
            const ranked = labels.map(function (label, index) {
                return { label: label, value: values[index] };
            }).sort(function (left, right) { return right.value - left.value; });
            traces = [{
                type: 'funnel',
                y: ranked.map(function (item) { return item.label; }),
                x: ranked.map(function (item) { return item.value; }),
                textinfo: 'value+percent initial',
                marker: {
                    color: ranked.map(function (_, index) { return palette[index % palette.length]; })
                },
                hovertemplate: '%{y}<br>' + dataset.unit + ' %{x:,.2f}<extra></extra>'
            }];
            layout = baseLayout(dataset, {
                margin: { l: 125, r: 30, t: 20, b: 35 }
            });
        } else if (chartType === 'sunburst') {
            if (values.some(function (value) { return value < 0; })) {
                showEmptyChart(element, 'Sunburst charts require non-negative category values.');
                return;
            }
            const positiveItems = labels.map(function (label, index) {
                return { label: label, value: values[index] };
            }).filter(function (item) { return item.value > 0; });
            const total = positiveItems.reduce(function (sum, item) { return sum + item.value; }, 0);
            traces = [{
                type: 'sunburst',
                labels: ['All categories'].concat(positiveItems.map(function (item) { return item.label; })),
                parents: [''].concat(positiveItems.map(function () { return 'All categories'; })),
                values: [total].concat(positiveItems.map(function (item) { return item.value; })),
                branchvalues: 'total',
                marker: {
                    colors: ['#244f8f'].concat(positiveItems.map(function (_, index) {
                        return palette[index % palette.length];
                    }))
                },
                hovertemplate: '%{label}<br>' + dataset.unit + ' %{value:,.2f}<extra></extra>'
            }];
            layout = baseLayout(dataset, { margin: { l: 8, r: 8, t: 8, b: 8 } });
        } else if (chartType === 'histogram') {
            traces = [{
                type: 'histogram',
                x: values,
                marker: { color: color, line: { color: '#fff', width: 1 } },
                opacity: 0.85,
                hovertemplate: dataset.unit + ' %{x:,.2f}<br>Count %{y}<extra></extra>'
            }];
            layout = baseLayout(dataset, {
                xaxis: { title: dataset.unit, gridcolor: '#edf1f6' },
                yaxis: { title: 'Frequency', gridcolor: '#edf1f6' },
                bargap: 0.08
            });
        } else if (chartType === 'box' || chartType === 'violin') {
            traces = [{
                type: chartType,
                y: values,
                x: values.map(function () { return dataset.title; }),
                name: dataset.title,
                boxpoints: 'outliers',
                points: 'outliers',
                line: { color: color },
                fillcolor: color + '2a',
                marker: { color: color, size: 5 },
                hovertemplate: dataset.unit + ' %{y:,.2f}<extra></extra>'
            }];
            layout = baseLayout(dataset, {
                showlegend: false,
                xaxis: { showticklabels: false, gridcolor: '#fff' },
                yaxis: { title: dataset.unit, gridcolor: '#edf1f6' }
            });
        } else if (chartType === 'scatter_bubble') {
            const maximum = Math.max.apply(null, values.map(Math.abs)) || 1;
            traces = [{
                type: 'scatter',
                mode: 'markers',
                x: labels,
                y: values,
                marker: {
                    color: color,
                    opacity: 0.72,
                    size: values.map(function (value) {
                        return 10 + Math.sqrt(Math.abs(value) / maximum) * 28;
                    }),
                    sizemode: 'diameter',
                    line: { color: '#fff', width: 1 }
                },
                text: labels,
                hovertemplate: '%{text}<br>' + dataset.unit + ' %{y:,.2f}<extra></extra>'
            }];
        } else if (chartType === 'polar_bar') {
            if (values.some(function (value) { return value < 0; })) {
                showEmptyChart(element, 'Polar bar charts require non-negative values.');
                return;
            }
            traces = [{
                type: 'barpolar',
                theta: labels,
                r: values,
                marker: { color: palette, line: { color: '#fff', width: 1 } },
                hovertemplate: '%{theta}<br>' + dataset.unit + ' %{r:,.2f}<extra></extra>'
            }];
            layout = baseLayout(dataset, {
                polar: {
                    radialaxis: { visible: true, gridcolor: '#e8edf4' },
                    angularaxis: { gridcolor: '#e8edf4' }
                },
                margin: { l: 32, r: 32, t: 24, b: 24 }
            });
        } else if (chartType === 'ecdf') {
            const sortedValues = values.slice().sort(function (left, right) { return left - right; });
            const cumulativePercent = sortedValues.map(function (_, index) {
                return (index + 1) * 100 / sortedValues.length;
            });
            traces = [{
                type: 'scatter',
                mode: 'lines',
                x: sortedValues,
                y: cumulativePercent,
                line: { color: color, width: 3, shape: 'hv' },
                hovertemplate: dataset.unit + ' %{x:,.2f}<br>At or below %{y:.1f}%<extra></extra>'
            }];
            layout = baseLayout(dataset, {
                xaxis: { title: dataset.unit, gridcolor: '#edf1f6' },
                yaxis: { title: 'Cumulative share', range: [0, 100], ticksuffix: '%', gridcolor: '#edf1f6' }
            });
        } else if (chartType === 'heatmap') {
            traces = [{
                type: 'heatmap',
                x: labels,
                y: [dataset.title],
                z: [values],
                colorscale: 'Tealgrn',
                hovertemplate: '%{x}<br>%{y}<br>' + dataset.unit + ' %{z:,.2f}<extra></extra>',
                colorbar: { title: dataset.unit, thickness: 10 }
            }];
            layout = baseLayout(dataset, {
                margin: { l: 110, r: 45, t: 20, b: 55 },
                yaxis: { automargin: true, gridcolor: '#fff' }
            });
        } else if (chartType === 'bullet') {
            const latest = values[values.length - 1] || 0;
            const average = values.reduce(function (sum, value) { return sum + value; }, 0) / values.length;
            const upper = Math.max(latest, average, 1) * 1.25;
            traces = [{
                type: 'indicator',
                mode: 'number+gauge+delta',
                value: latest,
                title: { text: labels[labels.length - 1] + ' vs monthly average' },
                number: { prefix: dataset.unit === '₹' ? '₹' : '', valueformat: ',.2f' },
                delta: { reference: average, valueformat: ',.2f', position: 'top' },
                gauge: {
                    shape: 'bullet',
                    axis: { range: [0, upper] },
                    bar: { color: color },
                    steps: [
                        { range: [0, upper * 0.55], color: '#eaf2f8' },
                        { range: [upper * 0.55, upper], color: '#d8eee8' }
                    ],
                    threshold: { line: { color: '#ed8b35', width: 3 }, value: average }
                }
            }];
            layout = baseLayout(dataset, { margin: { l: 28, r: 28, t: 55, b: 25 } });
        } else if (chartType === 'gantt') {
            const starts = labels.map(function (label) {
                return new Date(Date.parse('1 ' + label));
            });
            const durations = starts.map(function (start) {
                const nextMonth = new Date(start.getFullYear(), start.getMonth() + 1, 1);
                return nextMonth.getTime() - start.getTime();
            });
            traces = [{
                type: 'bar',
                orientation: 'h',
                x: durations,
                base: starts.map(function (start) { return start.toISOString(); }),
                y: labels.map(function () { return dataset.title; }),
                marker: { color: values, colorscale: 'Tealgrn', showscale: true },
                text: labels.map(function (label, index) {
                    return label + ' · ' + dataset.unit + ' ' + formatter.format(values[index]);
                }),
                hovertemplate: '%{text}<extra></extra>'
            }];
            layout = baseLayout(dataset, {
                barmode: 'overlay',
                xaxis: { type: 'date', title: 'Reporting period', gridcolor: '#edf1f6' },
                yaxis: { showgrid: false },
                margin: { l: 125, r: 55, t: 24, b: 48 }
            });
        } else {
            showEmptyChart(element, 'This chart style is not available for the selected data.');
            return;
        }

        element.className = 'visualization-chart';
        Plotly.newPlot(element, traces, layout, {
            responsive: true,
            displaylogo: false,
            modeBarButtonsToRemove: ['lasso2d', 'select2d']
        });
    }

    function comparisonTraces(comparable, chartType) {
        if (chartType === 'bar_column' || chartType === 'stacked') {
            return comparable.map(function (dataset, index) {
                return {
                    type: 'bar',
                    name: dataset.title,
                    x: dataset.labels,
                    y: dataset.values,
                    marker: { color: palette[index % palette.length] },
                    hovertemplate: '%{x}<br>' + dataset.unit + ' %{y:,.2f}<extra>%{fullData.name}</extra>'
                };
            });
        }
        if (chartType === 'radar') {
            return comparable.map(function (dataset, index) {
                return {
                    type: 'scatterpolar',
                    name: dataset.title,
                    theta: dataset.labels,
                    r: dataset.values,
                    fill: 'toself',
                    fillcolor: palette[index % palette.length] + '1c',
                    line: { color: palette[index % palette.length], width: 2 }
                };
            });
        }
        if (chartType === 'heatmap') {
            return [{
                type: 'heatmap',
                x: comparable[0].labels,
                y: comparable.map(function (dataset) { return dataset.title; }),
                z: comparable.map(function (dataset) { return dataset.values; }),
                colorscale: 'Tealgrn',
                colorbar: { title: comparable[0].unit }
            }];
        }
        if (chartType === 'cumulative') {
            return comparable.map(function (dataset, index) {
                let runningTotal = 0;
                const values = dataset.values.map(function (value) {
                    runningTotal += value;
                    return runningTotal;
                });
                return {
                    type: 'scatter',
                    name: dataset.title,
                    x: dataset.labels,
                    y: values,
                    mode: 'lines+markers',
                    line: { color: palette[index % palette.length], width: 2.5, shape: 'spline' },
                    marker: { color: palette[index % palette.length], size: 6 },
                    hovertemplate: '%{x}<br>Running total: ' + dataset.unit + ' %{y:,.2f}<extra>%{fullData.name}</extra>'
                };
            });
        }
        return comparable.map(function (dataset, index) {
            const trace = {
                type: 'scatter',
                name: dataset.title,
                x: dataset.labels,
                y: dataset.values,
                mode: chartType === 'scatter_bubble' ? 'markers' : 'lines+markers',
                line: {
                    color: palette[index % palette.length],
                    width: 2.5,
                    shape: chartType === 'step' ? 'hv' : 'spline'
                },
                marker: { color: palette[index % palette.length], size: 6 },
                hovertemplate: '%{x}<br>' + dataset.unit + ' %{y:,.2f}<extra>%{fullData.name}</extra>'
            };
            if (chartType === 'area') {
                trace.fill = index === 0 ? 'tozeroy' : 'tonexty';
                trace.fillcolor = palette[index % palette.length] + '24';
            }
            if (chartType === 'stacked') {
                trace.stackgroup = 'shared';
                trace.fill = 'tonexty';
            }
            if (chartType === 'scatter_bubble') {
                const maximum = Math.max.apply(null, dataset.values.map(Math.abs)) || 1;
                trace.marker = {
                    color: palette[index % palette.length],
                    opacity: 0.72,
                    size: dataset.values.map(function (value) {
                        return 9 + Math.sqrt(Math.abs(value) / maximum) * 22;
                    })
                };
            }
            return trace;
        });
    }

    function renderComparison(groups) {
        const section = document.getElementById('comparisonSection');
        const chart = document.getElementById('comparisonChart');
        const tabs = document.getElementById('comparisonTabs');
        if (!groups.length) {
            section.hidden = true;
            tabs.replaceChildren();
            Plotly.purge(chart);
            return;
        }
        section.hidden = false;
        if (!groups.some(function (group) { return group.key === activeComparisonKey; })) {
            activeComparisonKey = groups[0].key;
        }
        tabs.replaceChildren();
        groups.forEach(function (group) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'chart-style-tab' + (group.key === activeComparisonKey ? ' active' : '');
            button.setAttribute('role', 'tab');
            button.setAttribute('aria-selected', String(group.key === activeComparisonKey));
            button.textContent = group.label;
            button.addEventListener('click', function () {
                activeComparisonKey = group.key;
                renderComparison(groups);
            });
            tabs.appendChild(button);
        });
        const group = groups.find(function (item) { return item.key === activeComparisonKey; });
        const comparable = group.datasets;
        const requestedType = activeChart || 'bar_column';
        const productType = group.kind === 'category';
        const supported = productType
            ? new Set(['bar_column', 'line', 'radar', 'heatmap', 'scatter_bubble', 'step'])
            : new Set(['bar_column', 'line', 'area', 'stacked', 'radar', 'heatmap', 'scatter_bubble', 'step', 'cumulative']);
        const comparisonType = supported.has(requestedType) ? requestedType : 'bar_column';
        const styleNote = comparisonType === requestedType ? '' : ' The selected chart style is not suitable here, so a grouped bar chart is shown.';
        document.getElementById('comparisonDescription').textContent = productType
            ? 'Product names and companies are aligned across selected sources; per-source “Other” buckets are excluded.' + styleNote
            : 'Monthly totals with the same unit are compared on a shared timeline.' + styleNote;
        const layout = {
            autosize: true,
            paper_bgcolor: 'rgba(255,255,255,0)',
            plot_bgcolor: 'rgba(255,255,255,0)',
            margin: { l: 58, r: 25, t: 20, b: 65 },
            font: { family: 'Inter, Arial, sans-serif', color: '#596b83', size: 11 },
            xaxis: { gridcolor: '#edf1f6', automargin: true },
            yaxis: {
                title: comparable[0].unit,
                gridcolor: '#edf1f6',
                automargin: true
            },
            legend: { orientation: 'h', y: -0.28 },
            barmode: comparisonType === 'stacked' ? 'stack' : 'group',
            showlegend: true
        };
        if (comparisonType === 'radar') {
            layout.polar = {
                radialaxis: { visible: true, gridcolor: '#e8edf4' },
                angularaxis: { gridcolor: '#e8edf4' }
            };
        }
        Plotly.newPlot(chart, comparisonTraces(comparable, comparisonType), layout, {
            responsive: true,
            displaylogo: false,
            modeBarButtonsToRemove: ['lasso2d', 'select2d']
        });
    }

    function peakFor(dataset) {
        if (!dataset.values.length || !dataHasValues(dataset)) return null;
        const index = dataset.values.reduce(function (bestIndex, value, currentIndex, values) {
            return value > values[bestIndex] ? currentIndex : bestIndex;
        }, 0);
        return {
            label: dataset.labels[index],
            value: dataset.values[index]
        };
    }

    function buildOverview() {
        const data = Object.values(responseData.datasets);
        const months = data.reduce(function (maximum, dataset) {
            return dataset.kind === 'time' ? Math.max(maximum, dataset.labels.length) : maximum;
        }, 0);
        const items = [
            { label: 'Selected data sources', value: data.length, icon: 'fa-database', tone: 'blue' },
            { label: 'Chart styles', value: selectedCharts.size, icon: 'fa-chart-column', tone: 'teal' },
            { label: 'Months in range', value: months || 'Snapshot', icon: 'fa-calendar-days', tone: 'violet' },
            { label: 'Comparison groups', value: responseData.comparisons.length || '—', icon: 'fa-scale-balanced', tone: 'amber' }
        ];
        const overview = document.getElementById('visualizationOverview');
        overview.replaceChildren();
        items.forEach(function (item) {
            const stat = document.createElement('article');
            stat.className = 'visualization-stat';
            const icon = document.createElement('span');
            icon.className = 'visualization-stat-icon ' + item.tone;
            icon.innerHTML = '<i class="fas ' + item.icon + '" aria-hidden="true"></i>';
            const copy = document.createElement('div');
            copy.className = 'visualization-stat-copy';
            const label = document.createElement('span');
            label.className = 'visualization-stat-label';
            label.textContent = item.label;
            const value = document.createElement('strong');
            value.className = 'visualization-stat-value';
            value.textContent = String(item.value);
            copy.append(label, value);
            stat.append(icon, copy);
            overview.appendChild(stat);
        });
        const period = document.getElementById('resultsPeriod');
        period.textContent = formatDate(dateFrom.value) + ' — ' + formatDate(dateTo.value);
    }

    function formatDate(value) {
        if (!value) return '';
        const parsed = new Date(value + 'T00:00:00');
        return Number.isNaN(parsed.getTime())
            ? value
            : parsed.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
    }

    function isSnapshot(datasetId) {
        return [
            'supplier_outstanding', 'customer_outstanding',
            'supplier_advance_balance', 'customer_advance_balance',
            'inventory_units_category', 'inventory_value_category',
            'inventory_units_product', 'inventory_value_product',
            'low_stock', 'expired_stock', 'expiring_stock'
        ].includes(datasetId);
    }

    function buildSummaryTable() {
        const body = document.getElementById('visualizationSummaryRows');
        body.replaceChildren();
        Object.values(responseData.datasets).forEach(function (dataset) {
            const row = document.createElement('tr');
            const peak = peakFor(dataset);
            const valuesCell = document.createElement('td');
            valuesCell.className = 'summary-total';
            valuesCell.textContent = formatMetric(dataset.total, dataset.unit);
            const sourceCell = document.createElement('td');
            sourceCell.textContent = dataset.title;
            const peakCell = document.createElement('td');
            peakCell.textContent = peak
                ? peak.label + ' · ' + formatMetric(peak.value, dataset.unit)
                : 'No records';
            const averageCell = document.createElement('td');
            averageCell.textContent = dataset.kind === 'time' && dataset.values.length
                ? formatMetric(dataset.total / dataset.values.length, dataset.unit)
                : '—';
            const coverageCell = document.createElement('td');
            coverageCell.textContent = dataset.kind === 'time'
                ? dataset.labels.length + ' months'
                : isSnapshot(dataset.id)
                    ? dataset.labels.length + ' snapshot categories'
                    : dataset.labels.length + ' categories';
            row.append(sourceCell, valuesCell, peakCell, averageCell, coverageCell);
            body.appendChild(row);
        });
    }

    function buildInsights() {
        const panel = document.getElementById('visualizationInsights');
        panel.replaceChildren();
        const insights = [];
        Object.values(responseData.datasets).forEach(function (dataset) {
            const peak = peakFor(dataset);
            if (!peak) {
                insights.push({
                    title: dataset.title,
                    value: 'No records',
                    note: 'No values found for this selection.'
                });
            } else if (dataset.kind === 'time') {
                insights.push({
                    title: dataset.title,
                    value: formatMetric(peak.value, dataset.unit),
                    note: 'Highest month: ' + peak.label
                });
            } else {
                insights.push({
                    title: dataset.title,
                    value: peak.label,
                    note: 'Top category: ' + formatMetric(peak.value, dataset.unit)
                });
            }
        });
        insights.slice(0, 6).forEach(function (insight, index) {
            const card = document.createElement('article');
            card.className = 'visualization-insight-card';
            const icon = document.createElement('span');
            icon.className = 'visualization-insight-index';
            icon.textContent = String(index + 1).padStart(2, '0');
            const copy = document.createElement('div');
            const title = document.createElement('span');
            title.className = 'visualization-insight-title';
            title.textContent = insight.title;
            const value = document.createElement('strong');
            value.className = 'visualization-insight-value';
            value.textContent = insight.value;
            const note = document.createElement('span');
            note.className = 'visualization-insight-note';
            note.textContent = insight.note;
            copy.append(title, value, note);
            card.append(icon, copy);
            panel.appendChild(card);
        });
    }

    function renderTabs() {
        chartTabs.replaceChildren();
        selectedCharts.forEach(function (chartId) {
            const option = chartTypes.find(function (item) { return item.id === chartId; });
            if (!option) return;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'chart-style-tab' + (chartId === activeChart ? ' active' : '');
            button.setAttribute('role', 'tab');
            button.setAttribute('aria-selected', String(chartId === activeChart));
            button.textContent = option.label;
            button.addEventListener('click', function () {
                activeChart = chartId;
                renderCharts();
            });
            chartTabs.appendChild(button);
        });
    }

    function renderCharts() {
        if (!responseData) return;
        renderTabs();
        const data = Object.values(responseData.datasets);
        renderComparison(responseData.comparisons);
        chartGrid.querySelectorAll('.visualization-chart').forEach(function (chart) {
            Plotly.purge(chart);
        });
        chartGrid.replaceChildren();
        data.forEach(function (dataset) {
            const card = document.createElement('article');
            card.className = 'visualization-chart-card';
            const heading = document.createElement('div');
            heading.className = 'visualization-chart-card-header';
            const titleGroup = document.createElement('div');
            titleGroup.className = 'visualization-chart-title-group';
            const title = document.createElement('h3');
            title.textContent = dataset.title;
            const subtitle = document.createElement('span');
            subtitle.className = 'visualization-chart-subtitle';
            subtitle.textContent = dataset.kind === 'time'
                ? dataset.labels.length + ' monthly points · total ' + formatMetric(dataset.total, dataset.unit)
                : dataset.labels.length + ' categories · total ' + formatMetric(dataset.total, dataset.unit);
            titleGroup.append(title, subtitle);
            const actions = document.createElement('div');
            actions.className = 'visualization-chart-actions';
            const unit = document.createElement('span');
            unit.className = 'visualization-unit-pill';
            unit.textContent = dataset.unit;
            const download = document.createElement('button');
            download.type = 'button';
            download.className = 'chart-download-button';
            download.title = 'Download this chart as PNG';
            download.setAttribute('aria-label', 'Download ' + dataset.title + ' chart as PNG');
            download.innerHTML = '<i class="fas fa-image" aria-hidden="true"></i>';
            actions.append(unit, download);
            heading.append(titleGroup, actions);
            const chart = document.createElement('div');
            chart.dataset.chartId = dataset.id;
            card.append(heading, chart);
            chartGrid.appendChild(card);
            download.addEventListener('click', function () {
                if (!chart._fullLayout) {
                    showStatus('This selection has no chart image to export.', true);
                    return;
                }
                Plotly.downloadImage(chart, {
                    format: 'png',
                    filename: 'medicvista-' + dataset.id + '-' + activeChart,
                    width: 1200,
                    height: 720,
                    scale: 2
                }).catch(function () {
                    showStatus('Chart image export failed. Try the chart toolbar instead.', true);
                });
            });
            renderIndividualPlot(dataset, activeChart, chart);
        });
        results.hidden = false;
    }

    async function generate() {
        if (isLoading) return;
        if (!selectedCharts.size) {
            showStatus('Select at least one chart style.', true);
            return;
        }
        if (!selectedDatasets.size) {
            showStatus('Select at least one business data source.', true);
            return;
        }
        if (!dateFrom.value || !dateTo.value) {
            showStatus('Choose both a start date and an end date.', true);
            return;
        }
        if (typeof Plotly === 'undefined') {
            showStatus('The chart library did not load. Check your internet connection and reload this page.', true);
            return;
        }
        closePickers(null);
        isLoading = true;
        updateSelectionSummary();
        generateButton.classList.add('is-loading');
        exportCsvButton.disabled = true;
        page.setAttribute('aria-busy', 'true');
        showStatus('Loading and comparing selected data…', false, true);
        const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
        const requestKey = currentStateKey();
        try {
            const response = await fetch(page.dataset.apiUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify({
                    datasets: Array.from(selectedDatasets),
                    product_ids: Array.from(selectedProducts),
                    from_date: dateFrom.value,
                    to_date: dateTo.value
                })
            });
            const result = await response.json();
            if (!response.ok || !result.success) {
                throw new Error(result.error || 'Unable to load visualization data.');
            }
            if (requestKey !== currentStateKey()) {
                showStatus('Filters changed while loading. Generate again to refresh the dashboard.', false);
                return;
            }
            const comparisons = dataForComparison(result.datasets);
            responseData = Object.assign({}, result, {
                comparisons: comparisons,
                compatible: (comparisons.find(function (group) { return group.kind === 'time'; }) || {}).datasets || []
            });
            buildOverview();
            buildSummaryTable();
            buildInsights();
            activeChart = selectedCharts.has(activeChart)
                ? activeChart
                : selectedCharts.values().next().value;
            renderCharts();
            exportCsvButton.disabled = false;
            document.getElementById('visualizationEmptyState').hidden = true;
            showStatus('', false);
        } catch (error) {
            showStatus(error.message || 'Unable to load visualization data.', true);
        } finally {
            isLoading = false;
            generateButton.classList.remove('is-loading');
            page.setAttribute('aria-busy', 'false');
            updateSelectionSummary();
        }
    }

    function currentStateKey() {
        return JSON.stringify({
            datasets: Array.from(selectedDatasets).sort(),
            products: Array.from(selectedProducts).sort(),
            charts: Array.from(selectedCharts).sort(),
            from: dateFrom.value,
            to: dateTo.value
        });
    }

    function dataForComparison(datasetMap) {
        const entries = Object.values(datasetMap);
        const groups = new Map();
        entries.filter(dataHasValues).forEach(function (dataset) {
            let key;
            let kind;
            if (dataset.kind === 'time') {
                key = ['time', dataset.unit, dataset.labels.join('|')].join(':');
                kind = 'time';
            } else if (dataset.kind === 'category' && dataset.dimension === 'product') {
                key = ['product', dataset.unit, dataset.period_type || 'period'].join(':');
                kind = 'category';
            } else {
                return;
            }
            if (!groups.has(key)) {
                groups.set(key, {
                    key: key,
                    kind: kind,
                    unit: dataset.unit,
                    dimension: dataset.dimension,
                    datasets: []
                });
            }
            groups.get(key).datasets.push(dataset);
        });
        return Array.from(groups.values()).filter(function (group) {
            if (group.datasets.length < 2) return false;
            if (group.kind === 'time') {
                group.label = 'Monthly · ' + group.unit;
                return true;
            }
            const labels = [];
            group.datasets.forEach(function (dataset) {
                dataset.labels.forEach(function (label) {
                    if (label !== 'Other' && labels.indexOf(label) === -1) labels.push(label);
                });
            });
            if (!labels.length) return false;
            group.datasets = group.datasets.map(function (dataset) {
                const valuesByLabel = new Map(dataset.labels.map(function (label, index) {
                    return [label, dataset.values[index]];
                }));
                return Object.assign({}, dataset, {
                    labels: labels,
                    values: labels.map(function (label) { return valuesByLabel.get(label) || 0; })
                });
            });
            group.label = 'Products · ' + group.unit;
            return true;
        });
    }

    function syncPickerSelection() {
        document.querySelectorAll('.visualization-picker-option input[type="checkbox"]').forEach(function (checkbox) {
            const selected = checkbox.closest('[data-picker="datasets"]')
                ? selectedDatasets
                : checkbox.closest('[data-picker="products"]')
                    ? selectedProducts
                    : selectedCharts;
            checkbox.checked = selected.has(checkbox.value);
        });
        updateSelectionSummary();
    }

    function setSelection(datasetIds, chartIds) {
        selectedDatasets.clear();
        selectedCharts.clear();
        datasetIds.forEach(function (id) {
            if (datasets.some(function (item) { return item.id === id; })) selectedDatasets.add(id);
        });
        chartIds.forEach(function (id) {
            if (chartTypes.some(function (item) { return item.id === id; })) selectedCharts.add(id);
        });
        syncPickerSelection();
        markStale();
    }

    function localDateValue(value) {
        return [
            value.getFullYear(),
            String(value.getMonth() + 1).padStart(2, '0'),
            String(value.getDate()).padStart(2, '0')
        ].join('-');
    }

    function applyDateRange(preset) {
        let end = new Date();
        const start = new Date(end);
        if (preset === '30' || preset === '90' || preset === '365') {
            start.setDate(start.getDate() - (Number(preset) - 1));
        } else if (preset === 'month') {
            start.setDate(1);
        } else if (preset === 'fy') {
            start.setMonth(3, 1);
            if (end.getMonth() < 3) start.setFullYear(end.getFullYear() - 1);
        } else if (preset === 'previous-fy') {
            const currentFiscalStartYear = end.getMonth() >= 3
                ? end.getFullYear()
                : end.getFullYear() - 1;
            start.setFullYear(currentFiscalStartYear - 1, 3, 1);
            end = new Date(currentFiscalStartYear, 2, 31);
        }
        dateFrom.value = localDateValue(start);
        dateTo.value = localDateValue(end);
        document.querySelectorAll('[data-date-range]').forEach(function (button) {
            button.classList.toggle('active', button.dataset.dateRange === preset);
            button.setAttribute('aria-pressed', String(button.dataset.dateRange === preset));
        });
    }

    function exportCsv() {
        if (!responseData) return;
        const csvRows = [['Data source', 'Period or category', 'Value', 'Unit', 'Source total']];
        Object.values(responseData.datasets).forEach(function (dataset) {
            if (!dataset.labels.length) {
                csvRows.push([dataset.title, 'No records', '', dataset.unit, dataset.total]);
                return;
            }
            dataset.labels.forEach(function (label, index) {
                csvRows.push([
                    dataset.title,
                    label,
                    dataset.values[index],
                    dataset.unit,
                    dataset.total
                ]);
            });
        });
        const escapeCell = function (value) {
            return '"' + String(value == null ? '' : value).replace(/"/g, '""') + '"';
        };
        const csv = '\ufeff' + csvRows.map(function (row) {
            return row.map(escapeCell).join(',');
        }).join('\r\n');
        const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = 'medicvista-visualization-' + dateFrom.value + '-to-' + dateTo.value + '.csv';
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(function () { URL.revokeObjectURL(url); }, 0);
    }

    function resetView() {
        document.querySelectorAll('[data-smart-view], [data-date-range]').forEach(function (button) {
            button.classList.remove('active');
            button.setAttribute('aria-pressed', 'false');
        });
        responseData = null;
        activeComparisonKey = null;
        selectedProducts.clear();
        renderProductOptions([], 'Search by product name or company (type at least 2 characters).');
        setSelection([], []);
        dateFrom.value = defaultFromDate;
        dateTo.value = defaultToDate;
        activeChart = null;
        results.hidden = true;
        exportCsvButton.disabled = true;
        showStatus('', false);
        document.getElementById('visualizationEmptyState').hidden = false;
    }

    buildPickers();
    bindPicker(document.querySelector('[data-picker="charts"]'));
    bindPicker(document.querySelector('[data-picker="datasets"]'));
    bindPicker(document.querySelector('[data-picker="products"]'));
    document.addEventListener('click', function (event) {
        if (!event.target.closest('.visualization-multiselect')) closePickers(null);
    });
    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') closePickers(null);
    });
    document.querySelectorAll('[data-date-range]').forEach(function (button) {
        button.addEventListener('click', function () {
            applyDateRange(button.dataset.dateRange);
            markStale();
        });
    });
    document.querySelectorAll('[data-smart-view]').forEach(function (button) {
        button.addEventListener('click', function () {
            const view = smartViews[button.dataset.smartView];
            if (!view) return;
            document.querySelectorAll('[data-smart-view]').forEach(function (item) {
                item.classList.toggle('active', item === button);
                item.setAttribute('aria-pressed', String(item === button));
            });
            setSelection(view.datasets, view.charts);
            activeChart = view.charts[0];
            generate();
        });
    });
    exportCsvButton.addEventListener('click', exportCsv);
    resetViewButton.addEventListener('click', resetView);
    [dateFrom, dateTo].forEach(function (input) {
        input.addEventListener('change', function () {
            document.querySelectorAll('[data-date-range]').forEach(function (button) {
                button.classList.remove('active');
                button.setAttribute('aria-pressed', 'false');
            });
            markStale();
        });
    });
    generateButton.addEventListener('click', generate);
}());
