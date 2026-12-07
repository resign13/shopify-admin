<template>
  <PageHeader
    title="经营工作台"
    mobile-title="经营"
    mobile-description="让日常经营，心中有数"
    :description="personalScope ? '查看对应业务员的订单、销量与经营表现。' : '从经营表现到日常业务，一站掌握全局。'"
    eyebrow="OVERVIEW / 经营概览"
    ><span class="muted">更新于 {{ dateTime(data?.updatedAt) }}</span
    ><ElButton :loading="loading" @click="load(false, 'applied')"
      >刷新数据</ElButton
    ></PageHeader
  >
  <div v-if="isPhone" class="mobile-dashboard-range">
    <div><button v-for="item in dashboardDatePresets" :key="item.value" type="button" :class="{active: preset === item.value}" @click="setPreset(item.value)">{{ item.label }}</button></div>
    <button class="mobile-dashboard-filter" aria-label="经营筛选" :aria-expanded="mobileFilterOpen" aria-controls="mobile-dashboard-filters" @click="mobileFilterOpen = !mobileFilterOpen"><ElIcon><Filter /></ElIcon></button>
  </div>
  <section v-if="!isPhone" class="panel">
    <ResponsiveFilters aria-label="经营概览筛选" :active="{country:appliedGlobal.country,style:appliedGlobal.style,salespersonId:appliedGlobal.salespersonId,statuses:appliedGlobal.statuses ? appliedStatusLabel : ''}" :labels="{statuses: '订单状态'}" @submit="load(true)" @remove="removeMobileFilter" style="padding: 0; border: 0">
      <ElRadioGroup v-model="preset" @change="setPreset"
        ><ElRadioButton v-for="item in dashboardDatePresets" :key="item.value" :value="item.value">{{ item.label }}</ElRadioButton></ElRadioGroup
      ><ElDatePicker
        :model-value="dates"
        type="daterange"
        value-format="YYYY-MM-DD"
        range-separator="至"
        :clearable="false"
        start-placeholder="开始日期"
        end-placeholder="结束日期"
        @update:model-value="applyDateRange"
      /><ElSelect v-model="country" clearable filterable placeholder="全部国家"
        ><ElOption
          v-for="item in data?.filters.countries"
          :key="item"
          :label="item"
          :value="item" /></ElSelect
      ><ElSelect v-model="style" multiple collapse-tags collapse-tags-tooltip clearable filterable placeholder="全部款号" aria-label="款号筛选"
        ><ElOption
          v-for="item in data?.filters.styles"
          :key="item"
          :label="item"
          :value="item" /></ElSelect
      ><ElSelect v-if="auth.isSuperAdmin" v-model="salespersonId" clearable filterable placeholder="全公司业务员" aria-label="业务员筛选">
        <ElOption label="未分配订单" value="unassigned" />
        <ElOption v-for="person in salespeople" :key="person.id" :value="String(person.id)" :label="person.name" />
      </ElSelect><ElSelect v-model="statuses" multiple collapse-tags collapse-tags-tooltip clearable placeholder="全部订单状态" aria-label="订单状态筛选"><ElOption v-for="(label,value) in statusNames" :key="value" :label="label" :value="value" /></ElSelect><ElButton type="primary" native-type="submit" :loading="loading"
        >查询</ElButton
      >
    </ResponsiveFilters>
    <p v-if="!auth.isSuperAdmin" class="small-note">我的经营数据 · {{ auth.user?.name }}</p>
    <p class="small-note filter-scope">
      统计范围：{{ appliedRange }} · {{ appliedGlobal.country || "全部国家" }} ·
      {{ appliedGlobal.style || "全部款号"
      }} · {{ scopeLabel
      }} · {{ appliedStatusLabel }}<span v-if="hasDraftGlobal">；筛选已更改，点击查询应用</span>
    </p>
  </section>
  <section v-if="isPhone" v-show="mobileFilterOpen" id="mobile-dashboard-filters" class="mobile-dashboard-inline-filters" aria-label="经营筛选">
    <ElForm label-position="top" @submit.prevent="applyMobileFilters">
      <ElFormItem label="统计日期"><ElDatePicker :model-value="dates" type="daterange" value-format="YYYY-MM-DD" range-separator="至" :clearable="false" start-placeholder="开始日期" end-placeholder="结束日期" @update:model-value="applyDateRange" /></ElFormItem>
      <ElFormItem label="国家"><ElSelect v-model="country" clearable filterable placeholder="全部国家"><ElOption v-for="item in data?.filters.countries" :key="item" :value="item" :label="item" /></ElSelect></ElFormItem>
      <ElFormItem label="款号"><ElSelect v-model="style" multiple collapse-tags collapse-tags-tooltip clearable filterable placeholder="全部款号"><ElOption v-for="item in data?.filters.styles" :key="item" :value="item" :label="item" /></ElSelect></ElFormItem>
      <ElFormItem v-if="auth.isSuperAdmin" label="业务员"><ElSelect v-model="salespersonId" clearable filterable placeholder="全公司业务员"><ElOption label="未分配订单" value="unassigned"/><ElOption v-for="person in salespeople" :key="person.id" :value="String(person.id)" :label="person.name"/></ElSelect></ElFormItem>
      <ElFormItem label="订单状态"><ElSelect v-model="statuses" multiple collapse-tags collapse-tags-tooltip clearable placeholder="全部订单状态" aria-label="订单状态筛选"><ElOption v-for="(label,value) in statusNames" :key="value" :label="label" :value="value" /></ElSelect></ElFormItem>
      <div class="mobile-dashboard-filter-actions"><ElButton @click="mobileFilterOpen=false">收起筛选</ElButton><ElButton native-type="submit" type="primary" :loading="loading">查询</ElButton></div>
    </ElForm>
  </section>
  <ElAlert v-if="error" :title="error" type="error" :closable="false" show-icon
    ><ElButton link type="primary" @click="load(false, 'applied')"
      >重新加载</ElButton
    ></ElAlert
  >
  <ElSkeleton v-if="!data && loading" :rows="12" animated class="section-gap" />
  <div
    v-if="data"
    v-loading="loading"
    class="dashboard-content"
    :aria-busy="loading"
  >
    <div v-if="isPhone" class="mobile-dashboard-summary">
      <article class="mobile-dashboard-hero"><div><span>商品销售额 <small>USD</small></span><span class="mobile-dashboard-scope">{{ scopeLabel }}</span></div><strong>{{ money(data.metrics.amount) }}</strong><p><span>{{ changeText('amount') }}</span>较上一等长周期 · 不含运费</p></article>
      <div class="mobile-dashboard-kpis"><article v-for="item in metrics.filter(m => ['orders','units','customers'].includes(m.key))" :key="item.key"><small>{{ {orders:'有效订单',units:'销售件数',customers:'下单客户'}[item.key] }}</small><strong>{{ number(data.metrics[item.key]) }}</strong><span>{{ changeText(item.key) }}</span></article></div>
      <details class="mobile-dashboard-additional"><summary>平均每单与统计范围 <span>＋</span></summary><p>平均每单 {{ money(data.metrics.average) }} · {{ appliedRange }} · {{ appliedGlobal.country || '全部国家' }} · {{ appliedGlobal.style || '全部款号' }} · {{ appliedStatusLabel }}</p></details>
    </div>
    <div v-else class="metric-grid">
      <article v-for="metric in metrics" :key="metric.key" class="metric">
        <span>{{ metric.label }}</span
        ><strong>{{
          metric.amount
            ? money(data.metrics[metric.key])
            : data.metrics[metric.key].toLocaleString()
        }}</strong
        ><small
          :class="
            change(metric.key) === null
              ? 'muted'
              : change(metric.key) >= 0
                ? 'positive'
                : 'negative'
          "
          >{{ changeText(metric.key) }}</small
        ><small class="muted"> 对比上一等长周期</small>
      </article>
    </div>
    <div class="dashboard-grid">
      <section class="panel mobile-dashboard-trend">
        <div class="panel-title">
          <div>
            <h2>经营趋势</h2>
            <small>有效订单 · 按北京时间统计 · 不含运费</small>
          </div>
          <ElRadioGroup v-model="trendMetric"
            ><ElRadioButton value="orders">订单数</ElRadioButton
            ><ElRadioButton value="amount"
              >商品金额</ElRadioButton
            ></ElRadioGroup
          >
        </div>
        <TrendChart :points="data.trend" :metric="trendMetric" />
      </section>
      <section v-if="isPhone" class="mobile-dashboard-status"><div class="mobile-section-title"><h2>订单状态</h2><RouterLink to="/orders">查看订单 →</RouterLink></div><div><RouterLink v-for="(label,status) in statusNames" :key="status" :to="{path:'/orders',query:{...appliedGlobal,statuses:undefined,status}}"><span>{{ label }}</span><strong>{{ number(data.statusCounts[status]) }}</strong></RouterLink></div></section>
      <section v-if="!isPhone" class="panel">
        <div class="panel-title">
          <h2>订单状态</h2>
          <small>当前筛选</small>
        </div>
        <div
          v-for="(label, status) in statusNames"
          :key="status"
          class="ranking-row"
        >
          <span class="rank-number"
            ><span
              class="status-dot"
              style="display: block; background: #93b4f8"
            ></span
          ></span>
          <div class="ranking-body">
            <div>
              <RouterLink
                :to="{
                  path: '/orders',
                  query: {
                    ...appliedGlobal,
                    statuses: undefined,
                    status,
                  },
                }"
                >{{ label }}</RouterLink
              ><strong>{{ data.statusCounts[status] || 0 }}</strong>
            </div>
            <div class="rank-track">
              <span
                :style="{
                  width: `${
                    ((data.statusCounts[status] || 0) /
                      Math.max(
                        1,
                        Object.values(data.statusCounts).reduce(
                          (a, b) => a + b,
                          0,
                        ),
                      )) *
                    100
                  }%`,
                }"
              ></span>
            </div>
          </div>
        </div>
        <p class="small-note">点击状态查看订单明细</p>
      </section>
    </div>
    <section class="panel style-performance-panel">
      <div class="panel-title style-performance-title">
        <div>
          <h2 :id="styleFilterId">款号商品表现</h2>
          <small>{{ stylePersonalScope ? '按款号汇总对应业务员的订单，展开查看颜色 SKU 和真实尺码销量。' : '按款号汇总颜色 SKU，展开查看每个真实尺码的销量与库存。' }}</small>
        </div>
        <div class="inline-actions">
          <ElRadioGroup
            v-if="!stylePersonalScope"
            v-model="velocityWindow"
            size="small"
            aria-label="预计可售天数的周转窗口"
            @change="changeVelocityWindow"
          >
            <ElRadioButton value="7">近 7 天周转</ElRadioButton>
            <ElRadioButton value="30">近 30 天周转</ElRadioButton>
          </ElRadioGroup>
          <ElButton
            size="small"
            :loading="stylePerformanceLoading"
            @click="loadStylePerformance(false)"
            >刷新</ElButton
          >
          <ElButton
            class="style-export-button"
            size="small"
            :loading="styleExporting"
            :disabled="stylePerformanceLoading || !stylePerformance.total || !!stylePerformanceError"
            title="导出当前已查询条件下的全部款号，不限当前页"
            @click="exportStylePerformance"
            >{{ styleExportPosition == null ? "导出 Excel" : exportQueueLabel(styleExportPosition) }}</ElButton
          >
        </div>
      </div>
      <ResponsiveFilters class="style-performance-filters" :aria-labelledby="styleFilterId" @submit="loadStylePerformance(true)">
        <ElInput
          v-model="styleKeyword"
          clearable
          placeholder="搜索款号、颜色 SKU 或商品名称"
          @clear="loadStylePerformance(true)"
        />
        <div class="style-report-date mobile-filter-field">
          <label :for="styleDateIds[0]" class="date-sr-only">开始日期</label>
          <label :for="styleDateIds[1]" class="date-sr-only">结束日期</label>
          <ElDatePicker
            :id="styleDateIds"
            :model-value="dates"
            type="daterange" value-format="YYYY-MM-DD" range-separator="至" :clearable="false"
            start-placeholder="开始日期" end-placeholder="结束日期"
            @update:model-value="applyDateRange"
          />
        </div>
        <ElSelect
          v-model="styleCategory"
          clearable
          placeholder="全部分类"
          @change="loadStylePerformance(true)"
        >
          <ElOption
            v-for="item in data.filters.categories || []"
            :key="item.key"
            :label="item.label"
            :value="item.key"
          />
        </ElSelect>
        <ElSelect
          v-if="!stylePersonalScope"
          v-model="styleRisk"
          clearable
          placeholder="全部库存状态"
          @change="loadStylePerformance(true)"
        >
          <ElOption label="欠货" value="backordered" /><ElOption label="无库存" value="out_of_stock" />
          <ElOption label="周转期无销量" value="no_sales" />
          <ElOption label="预计 7 天内售罄" value="critical" />
          <ElOption label="预计 7–30 天售罄" value="warning" />
          <ElOption label="库存健康" value="healthy" />
        </ElSelect>
        <ElSelect
          v-model="styleSort"
          placeholder="排序方式"
          @change="loadStylePerformance(true)"
        >
          <ElOption label="销量" value="units" />
          <ElOption label="金额" value="amount" />
          <ElOption v-if="!stylePersonalScope" label="现货余额" value="stock" />
          <ElOption v-if="!stylePersonalScope" label="预计可售天数" value="estimatedDays" />
          <ElOption label="最近销售时间" value="lastSoldAt" />
        </ElSelect>
        <ElSelect
          v-model="styleDirection"
          class="sort-direction"
          aria-label="排序方向"
          @change="loadStylePerformance(true)"
        >
          <ElOption label="从高到低" value="desc" />
          <ElOption label="从低到高" value="asc" />
        </ElSelect>
        <ElSelect
          v-if="auth.isSuperAdmin"
          v-model="styleSalespersonId"
          clearable filterable
          placeholder="沿用上方业务员"
          aria-label="款号业务员筛选"
          class="style-salesperson"
          @change="loadStylePerformance(true)"
        >
          <ElOption label="沿用上方业务员" value="" />
          <ElOption label="全公司业务员" value="all" />
          <ElOption label="未分配订单" value="unassigned" />
          <ElOption v-for="person in salespeople" :key="person.id" :value="String(person.id)" :label="person.name" />
        </ElSelect>
        <ElButton native-type="submit" type="primary" :loading="stylePerformanceLoading">查询</ElButton>
      </ResponsiveFilters>
      <details class="mobile-explanation" :open="!isPhone"><summary>统计口径与计算说明</summary>
      <p v-if="stylePerformance.salesWindow" class="small-note calculation-note">
        销量、金额按 {{ stylePerformance.salesWindow.dateFrom }} 至 {{ stylePerformance.salesWindow.dateTo }} 统计；
        日均销量 = 筛选销量 ÷ {{ stylePerformance.salesWindow.days }} 个自然日。排除已取消订单，不含运费，按订单保存汇率折合 USD。
        <template v-if="!stylePersonalScope">库存各项为当前余额。预计可售天数 = 可用现货 ÷ 截至北京时间 {{ stylePerformance.velocityWindow.dateTo }} 的近 {{ stylePerformance.velocityWindow.days }} 天日均销量，不随统计日期变化；无销量时不估算。</template>
        <template v-else>仅统计所选业务员的订单；共享库存请在库存管理查看，个人视图不计算公司周转。</template>
      </p>
      <p class="small-note">当前款号数据范围：{{ styleScopeLabel }}</p>
      </details>
      <ElAlert
        v-if="stylePerformanceError"
        :title="stylePerformanceError"
        type="error"
        :closable="false"
        show-icon
        ><ElButton link type="primary" @click="loadStylePerformance(false)"
          >重试款号数据</ElButton
        ></ElAlert
      >
      <div
        v-loading="stylePerformanceLoading"
        :aria-busy="stylePerformanceLoading"
      >
        <template v-if="stylePerformance.items">
          <button v-if="isPhone" class="mobile-style-summary-toggle" @click="mobileStyleSummary = !mobileStyleSummary">{{ number(stylePerformance.summary?.styleCount) }} 个款号 · {{ number(stylePerformance.summary?.units) }} 件<span>{{ mobileStyleSummary ? '收起汇总 −' : '汇总 ＋' }}</span></button>
          <div v-show="!isPhone || mobileStyleSummary" class="style-summary-grid">
            <div>
              <span>款号</span
              ><strong>{{
                number(stylePerformance.summary?.styleCount)
              }}</strong>
            </div>
            <div>
              <span>筛选销量</span
              ><strong>{{ number(stylePerformance.summary?.units) }} 件</strong>
            </div>
            <div>
              <span>商品金额</span
              ><strong>{{
                money(stylePerformance.summary?.amount || 0)
              }}</strong>
            </div>
            <div v-if="!stylePersonalScope">
              <span>当前库存</span
              ><strong>{{ number(stylePerformance.summary?.stock) }}</strong>
            </div>
            <div v-if="!stylePersonalScope"><span>可用现货</span><strong>{{ number(stylePerformance.summary?.availableStock) }}</strong></div>
            <div v-if="!stylePersonalScope"><span>欠货件数 / 尺码数</span><strong>{{ number(stylePerformance.summary?.shortageUnits) }} / {{ number(stylePerformance.summary?.shortageSizeCount) }}</strong></div>
            <div v-if="!stylePersonalScope">
              <span>合同未送</span
              ><strong>{{
                number(stylePerformance.summary?.contractPending)
              }}</strong>
            </div>
            <div v-if="!stylePersonalScope">
              <span>待验货</span
              ><strong>{{
                number(stylePerformance.summary?.pendingInspection)
              }}</strong>
            </div>
            <div v-if="!stylePersonalScope">
              <span>合格</span
              ><strong>{{
                number(stylePerformance.summary?.pendingInbound)
              }}</strong>
            </div>
            <div v-if="!stylePersonalScope"><span>待打回次品</span><strong>{{ number(stylePerformance.summary?.defectivePending) }}</strong></div>
            <div v-if="!stylePersonalScope" class="temporary"><span>临时库存</span><strong>{{ number(stylePerformance.summary?.temporaryStock) }}</strong></div>
            <div v-if="!stylePersonalScope" class="temporary"><span>临时待入库</span><strong>{{ number(stylePerformance.summary?.temporaryInbound) }}</strong></div>
          </div>
          <ElEmpty
            v-if="!stylePerformance.items.length"
            description="当前筛选暂无款号数据，可调整日期或其他筛选条件"
            :image-size="70"
          />
          <AdaptiveTable
            v-else
            :data="stylePerformance.items"
            row-key="styleCode"
            size="small"
            class="style-performance-table"
            :mobile-tools="false"
            :mobile-actions="false"
          >
            <template v-if="isPhone" #mobile-card="{row,index}"><button class="mobile-performing-row" @click="openStyle(row)"><span class="mobile-performing-rank">{{ String(index+1+(stylePage-1)*stylePageSize).padStart(2,'0') }}</span><span><strong>{{ row.styleCode }}</strong><small>{{ row.colorSkuCount }} 个颜色 SKU<span v-if="!stylePersonalScope"> · {{ riskName(row.risk) }}</span></small></span><span><strong>{{ money(row.amount) }}</strong><small>{{ number(row.units) }} 件</small></span><ElIcon><ArrowRight/></ElIcon></button></template>
            <ElTableColumn label="款号 / 商品" min-width="180" fixed="left">
              <template #default="{ row }"
                ><button
                  class="style-link"
                  :title="row.styleCode"
                  @click="openStyle(row)"
                >
                  {{ row.styleCode }}</button
                ><small class="style-name">{{
                  row.name || "未命名商品"
                }}</small></template
              >
            </ElTableColumn>
            <ElTableColumn label="销量" prop="units" width="86" align="right" />
            <ElTableColumn label="金额" width="110" align="right"
              ><template #default="{ row }">{{
                money(row.amount)
              }}</template></ElTableColumn
            >
            <ElTableColumn
              label="颜色 SKU"
              prop="colorSkuCount"
              width="88"
              align="right"
            />
            <ElTableColumn v-if="!stylePersonalScope"
              label="现货余额"
              prop="stock"
              width="92"
              align="right"
            />
            <ElTableColumn label="日均销量" width="92" align="right"
              ><template #default="{ row }">{{
                row.averageDailyUnits || 0
              }}</template></ElTableColumn
            >
            <ElTableColumn v-if="!stylePersonalScope" label="预计可售" width="105" align="right"
              ><template #default="{ row }">{{
                daysText(row)
              }}</template></ElTableColumn
            >
            <ElTableColumn v-if="!stylePersonalScope" label="状态" width="132"
              ><template #default="{ row }"
                ><ElTag :type="riskType(row.risk)" size="small">{{
                  riskName(row.risk)
                }}</ElTag></template
              ></ElTableColumn
            >
            <ElTableColumn label="最近销售时间" width="170"
              ><template #default="{ row }">{{
                dateTime(row.lastSoldAt)
              }}</template></ElTableColumn
            >
            <ElTableColumn label="操作" width="90" fixed="right"
              ><template #default="{ row }"
                ><ElButton
                  link
                  type="primary"
                  size="small"
                  @click="openStyle(row)"
                  >查看明细</ElButton
                ></template
              ></ElTableColumn
            >
          </AdaptiveTable>
          <div
            class="table-footer style-performance-footer"
            v-if="stylePerformance.total"
          >
            <span
              >显示第
              {{
                (stylePerformance.page - 1) * stylePerformance.pageSize + 1
              }}–{{
                Math.min(
                  stylePerformance.page * stylePerformance.pageSize,
                  stylePerformance.total,
                )
              }}
              条，共 {{ stylePerformance.total }} 个款号</span
            >
            <ElPagination
              :current-page="stylePage"
              :page-size="stylePageSize"
              layout="sizes, prev, pager, next"
              :pager-count="5"
              :page-sizes="[10, 25, 50]"
              :total="stylePerformance.total"
              size="small"
              @current-change="changeStylePage"
              @size-change="changeStylePageSize"
            />
          </div>
        </template>
        <ElSkeleton v-else-if="stylePerformanceLoading" :rows="5" animated />
      </div>
      <ElDrawer
        v-model="styleDrawerVisible"
        :title="`款号 ${selectedStyle?.styleCode || ''} 明细`"
        size="min(1120px, 96vw)"
      >
        <ElSkeleton v-if="styleDetailLoading" :rows="8" animated />
        <ElAlert
          v-else-if="styleDetailError"
          :title="styleDetailError"
          type="error"
          :closable="false"
          show-icon
          ><ElButton link type="primary" @click="openStyle(selectedStyle)"
            >重新加载明细</ElButton
          ></ElAlert
        >
        <template v-else-if="styleDetail">
          <p class="small-note calculation-note">
            销售统计：{{ styleDetail.salesWindow.dateFrom }} 至
            {{ styleDetail.salesWindow.dateTo }} ·
            {{ appliedStyleQuery.country || "全部国家" }} · {{ styleScopeLabel }}。日均销量按该区间的 {{ styleDetail.salesWindow.days }} 个自然日计算。
            <template v-if="!stylePersonalScope">预计可售天数使用独立周转窗口：{{ styleDetail.velocityWindow.dateFrom }} 至 {{ styleDetail.velocityWindow.dateTo }}（北京时间）。</template>
            点击行首箭头展开尺码。
          </p>
          <div class="style-detail-summary">
            <div>
              <span>颜色 SKU</span
              ><strong>{{ styleDetail.items.length }}</strong>
            </div>
            <div v-for="item in styleInventoryMetrics" :key="item.key" :class="{temporary: item.temporary}">
              <span>{{ item.label }}</span
              ><strong>{{
                number(
                  styleDetail.items.reduce(
                    (sum, row) => sum + row[item.key],
                    0,
                  ),
                )
              }}</strong>
            </div>
          </div>
          <AdaptiveTable
            :data="styleDetail.items"
            row-key="productId"
            size="small"
            class="style-detail-table"
          >
            <ElTableColumn type="expand"
              ><template #default="{ row }"
                ><div class="size-detail">
                  <h3>
                    {{ row.colorName || row.productCode || row.sku }} · 尺码明细
                  </h3>
                  <AdaptiveTable
                    :data="row.sizes"
                    size="small"
                    row-key="sizeCode"
                    empty-text="此颜色 SKU 暂无尺码数据"
                    ><ElTableColumn
                      prop="sizeCode"
                      label="尺码"
                      min-width="95"
                    /><ElTableColumn
                      prop="units"
                      label="销量"
                      width="70"
                      align="right"
                    /><ElTableColumn label="金额" width="105" align="right"
                      ><template #default="{ row: size }">{{
                        money(size.amount)
                      }}</template></ElTableColumn
                    ><ElTableColumn
                      v-for="item in styleInventoryMetrics"
                      :key="item.key"
                      :prop="item.key" :class-name="item.temporary ? 'temp-cell' : ''"
                      :label="item.label"
                      width="86"
                      align="right"
                    /><ElTableColumn
                      prop="averageDailyUnits"
                      label="日均销量"
                      width="92"
                      align="right"
                    /><ElTableColumn v-if="!stylePersonalScope" label="预计可售" width="105" align="right"
                      ><template #default="{ row: size }">{{
                        daysText(size)
                      }}</template></ElTableColumn
                    ><ElTableColumn v-if="!stylePersonalScope" label="状态" width="130"
                      ><template #default="{ row: size }"
                        ><ElTag :type="riskType(size.risk)" size="small">{{
                          riskName(size.risk)
                        }}</ElTag></template
                      ></ElTableColumn
                    ></AdaptiveTable
                  >
                </div></template
              ></ElTableColumn
            >
            <ElTableColumn label="颜色 SKU" min-width="145"
              ><template #default="{ row }"
                ><span class="sku">{{ row.productCode || row.sku }}</span
                ><small class="style-name">{{
                  row.colorName || "未填写色号"
                }}</small></template
              ></ElTableColumn
            >
            <ElTableColumn label="销量" prop="units" width="80" align="right" />
            <ElTableColumn label="金额" width="105" align="right"
              ><template #default="{ row }">{{
                money(row.amount)
              }}</template></ElTableColumn
            >
            <ElTableColumn
              v-for="item in styleInventoryMetrics"
              :key="item.key"
              :label="item.label"
              :prop="item.key" :class-name="item.temporary ? 'temp-cell' : ''"
              width="86"
              align="right"
            />
            <ElTableColumn v-if="!stylePersonalScope" label="预计可售" width="95" align="right"
              ><template #default="{ row }">{{
                daysText(row)
              }}</template></ElTableColumn
            >
            <ElTableColumn v-if="!stylePersonalScope" label="状态" width="130"
              ><template #default="{ row }"
                ><ElTag :type="riskType(row.risk)" size="small">{{
                  riskName(row.risk)
                }}</ElTag></template
              ></ElTableColumn
            >
          </AdaptiveTable>
          <div class="inline-actions style-detail-links">
            <RouterLink
              :to="{
                path: '/products',
                query: { keyword: styleDetail.styleCode },
              }"
              ><ElButton size="small">查看商品</ElButton></RouterLink
            ><RouterLink
              :to="{
                path: '/inventory',
                query: { keyword: styleDetail.styleCode },
              }"
              ><ElButton size="small">查看库存</ElButton></RouterLink
            >
          </div>
        </template>
      </ElDrawer>
    </section>
    <section class="panel country-panel" :class="{'mobile-dashboard-collapsible':isPhone}">
      <div class="panel-title">
        <h2>国家分布</h2>
        <button v-if="isPhone" @click="mobileCountries = !mobileCountries">{{ mobileCountries ? '收起 −' : '展开 ＋' }}</button><small v-else>订单数 / 商品金额</small>
      </div>
      <ElEmpty
        v-if="!data.countries.length"
        description="暂无国家数据"
        :image-size="70"
      />
      <div v-show="!isPhone || mobileCountries" class="country-grid">
        <div
          v-for="item in data.countries"
          :key="item.country"
          class="ranking-row"
        >
          <div class="ranking-body">
            <div>
              <span>{{ item.country }}</span
              ><strong>{{ item.orders }} 单</strong>
            </div>
            <small>{{ money(item.amount) }}</small>
          </div>
        </div>
      </div>
    </section>
    <section v-if="!personalScope" class="panel">
      <div class="panel-title">
        <h2>当前业务快照</h2>
        <button v-if="isPhone" @click="mobileSnapshot = !mobileSnapshot">{{ mobileSnapshot ? '收起 −' : '展开 ＋' }}</button><ElTag v-else type="info">当前全库 · 不受上方筛选影响</ElTag>
      </div>
      <div v-show="!isPhone || mobileSnapshot" class="snapshot-grid">
        <div>
          <span>待付款订单</span
          ><strong>{{ data.snapshot.statuses.pending_payment || 0 }}</strong>
        </div>
        <div>
          <span>待发货订单</span
          ><strong>{{ data.snapshot.statuses.paid || 0 }}</strong>
        </div>
        <div>
          <span>当前库存</span
          ><strong>{{ data.snapshot.stock.toLocaleString() }}</strong>
        </div>
        <div v-if="!personalScope"><span>可用现货</span><strong>{{ number(data.snapshot.availableStock) }}</strong></div>
        <div v-if="!personalScope"><span>欠货件数 / 尺码数</span><strong>{{ number(data.snapshot.shortageUnits) }} / {{ number(data.snapshot.shortageSizeCount) }}</strong></div>
        <div>
          <span>合同未送</span
          ><strong>{{ data.snapshot.pending.toLocaleString() }}</strong>
        </div>
        <div>
          <span>待验货</span
          ><strong>{{
            (data.snapshot.inspection || 0).toLocaleString()
          }}</strong>
        </div>
        <div>
          <span>合格</span
          ><strong>{{ (data.snapshot.inbound || 0).toLocaleString() }}</strong>
        </div>
        <div>
          <span>零库存尺码</span><strong>{{ data.snapshot.empty }}</strong>
        </div>
        <div v-if="!personalScope"><span>待打回次品</span><strong>{{ number(data.snapshot.defectivePending) }}</strong></div>
        <div v-if="!personalScope" class="temporary"><span>临时库存</span><strong>{{ number(data.snapshot.temporaryStock) }}</strong></div>
        <div v-if="!personalScope" class="temporary"><span>临时待入库</span><strong>{{ number(data.snapshot.temporaryInbound) }}</strong></div>
      </div>
    </section>
    <section class="panel">
      <div class="panel-title">
        <h2>最近订单</h2>
        <RouterLink class="small-note" to="/orders">查看全部订单 →</RouterLink>
      </div>
      <AdaptiveTable :data="data.recentOrders" :mobile-tools="false"
        ><template v-if="isPhone" #mobile-card="{row}"><RouterLink class="mobile-dashboard-order" :to="{path:'/orders',query:{orderId:row.id}}"><span class="mobile-dashboard-initial">{{ (row.userName || '客').slice(0,1) }}</span><span><strong>{{ row.orderNo }}</strong><small>{{ row.userName }} · {{ row.country }}</small></span><ElTag type="info">{{ statusNames[row.status] }}</ElTag></RouterLink></template><ElTableColumn label="订单号"
          ><template #default="{ row }"
            ><RouterLink
              :to="{ path: '/orders', query: { orderId: row.id } }"
              style="color: var(--accent)"
              >{{ row.orderNo }}</RouterLink
            ></template
          ></ElTableColumn
        ><ElTableColumn prop="userName" label="客户" /><ElTableColumn
          prop="country"
          label="国家"
        /><ElTableColumn label="商品金额" align="right"
          ><template #default="{ row }">{{
            money(row.goodsAmount,row.currency)
          }}</template></ElTableColumn
        ><ElTableColumn label="状态"
          ><template #default="{ row }"
            ><ElTag type="info">{{ statusNames[row.status] }}</ElTag></template
          ></ElTableColumn
        ><ElTableColumn label="下单时间"
          ><template #default="{ row }">{{
            dateTime(row.createdAt)
          }}</template></ElTableColumn
        ></AdaptiveTable
      >
    </section>
  </div>
</template>
<script setup>
import { errorMessage } from '../utils/adminErrors.js';
import ResponsiveFilters from "../components/ResponsiveFilters.vue";
import { Filter, ArrowRight } from '@element-plus/icons-vue';
import { useResponsive } from '../composables/responsive';
const { isPhone } = useResponsive();
const mobileFilterOpen = ref(false), mobileStyleSummary = ref(false), mobileCountries = ref(false), mobileSnapshot = ref(false);
function applyMobileFilters() { load(true); }
import AdaptiveTable from "../components/AdaptiveTable";
import {
  computed,
  defineAsyncComponent,
  onBeforeUnmount,
  onMounted,
  ref,
  useId,
  watch,
} from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { useAdminAuthStore } from "../stores/auth";
import PageHeader from "../components/PageHeader.vue";
import { stylePerformanceQuery, stylePerformanceExportQuery, isPersonalStyleScope } from "../utils/styleSalesperson";
import { dashboardDatePresets, defaultDashboardPreset, dashboardPresetDates as presetDates, dashboardDateFilter, matchDashboardPreset } from "../utils/dashboardDates";
import { api, useQueuedDownload, exportQueueLabel, notifyError, money, dateTime, statusNames } from "../composables/workbench";
const TrendChart = defineAsyncComponent(
  () => import("../components/TrendChart.vue"),
);
const auth = useAdminAuthStore(), salespersonId = ref(""), salespeople = ref([]);
const personalScope = computed(() => auth.userRole === "sales" || !!appliedGlobal.value.salespersonId);
const scopeLabel = computed(() => auth.userRole === "sales" ? `我的数据 · ${auth.user?.name || ""}` :
  appliedGlobal.value.salespersonId === "unassigned" ? "未分配订单" :
  salespeople.value.find(person => String(person.id) === appliedGlobal.value.salespersonId)?.name || "全公司");
const route = useRoute(),
  router = useRouter();
const data = ref(),
  loading = ref(false),
  error = ref("");
const preset = ref(defaultDashboardPreset),
  dates = ref([]),
  country = ref(""),
  style = ref([]), statuses = ref([]);
function removeMobileFilter(key) {
  if (key === 'country') country.value = '';
  if (key === 'style') style.value = [];
  if (key === 'statuses') statuses.value = [];
  if (key === 'salespersonId') salespersonId.value = '';
  load(true);
}
const appliedGlobal = ref({}),
  appliedPreset = ref(defaultDashboardPreset),
  trendMetric = ref("orders");
const styleFilterId = useId();
const styleDateIds = [styleFilterId + "-from", styleFilterId + "-to"];
const stylePerformance = ref({ items: null, summary: {} });
const stylePerformanceLoading = ref(false),
  stylePerformanceError = ref("");
const styleExporting = ref(false);
const { position: styleExportPosition, download: downloadStyles } = useQueuedDownload();
const styleSalespersonId = ref("");
const styleKeyword = ref(""),
  styleCategory = ref(""),
  styleRisk = ref("");
const styleSort = ref("units"),
  styleDirection = ref("desc"),
  velocityWindow = ref("7");
const stylePage = ref(1),
  stylePageSize = ref(10),
  requestedStyleQuery = ref(null),
  appliedStyleQuery = ref({});
const styleDrawerVisible = ref(false),
  styleDetailLoading = ref(false);
const styleDetail = ref(null),
  styleDetailError = ref(""),
  selectedStyle = ref(null);
const metrics = [
  { key: "orders", label: "有效订单数" },
  { key: "amount", label: "商品金额（折合 USD）", amount: true },
  { key: "units", label: "下单商品件数" },
  { key: "average", label: "平均每单（折合 USD）", amount: true },
  { key: "customers", label: "下单客户数" },
];
const allInventoryMetrics = [
  { key: "stock", label: "现货余额" },
  { key: "availableStock", label: "可用现货" },
  { key: "shortageUnits", label: "欠货件数" },
  { key: "contractPending", label: "合同未送" },
  { key: "pendingInspection", label: "待验货" },
  { key: "defectivePending", label: "次品" },
  { key: "pendingInbound", label: "合格" },
  { key: "temporaryStock", label: "临时库存", temporary: true },
  { key: "temporaryInbound", label: "临时待入库", temporary: true },
];
const stylePersonalScope = computed(() => isPersonalStyleScope(appliedStyleQuery.value, auth.userRole === "sales"));
const styleInventoryMetrics = computed(() => stylePersonalScope.value ? [] : allInventoryMetrics);
const styleScopeLabel = computed(() => auth.userRole === "sales" ? `我的数据 · ${auth.user?.name || ""}` :
  appliedStyleQuery.value.salespersonId === "unassigned" ? "未分配订单" :
  salespeople.value.find(person => String(person.id) === appliedStyleQuery.value.salespersonId)?.name || "全公司");
const appliedRange = computed(
  () =>
    `${appliedGlobal.value.dateFrom || "—"} 至 ${appliedGlobal.value.dateTo || "—"}`,
);
const appliedStatusLabel = computed(() => (appliedGlobal.value.statuses || "").split(",").filter(Boolean).map(value => statusNames[value]).join("、") || "全部订单状态");
const hasDraftGlobal = computed(
  () => queryKey(globalQuery()) !== queryKey(appliedGlobal.value),
);
function number(value) {
  return Number(value || 0).toLocaleString();
}
function riskName(value) {
  return (
    {
      backordered: "欠货",
      historical: "仅历史",
      out_of_stock: "无库存",
      no_sales: "周转期无销量",
      critical: "7 天内售罄",
      warning: "7–30 天售罄",
      healthy: "库存健康",
    }[value] || "待观察"
  );
}
function riskType(value) {
  return (
    {
      backordered: "danger",
      historical: "info",
      out_of_stock: "danger",
      no_sales: "info",
      critical: "danger",
      warning: "warning",
      healthy: "success",
    }[value] || "info"
  );
}
function daysText(item) {
  if (item?.historicalOnly) return "—";
  if (Number(item?.shortageUnits || 0) > 0) return "欠货待补";
  if (!item || Number(item.availableStock ?? item.stock ?? 0) <= 0) return "无库存";
  if (!Number(item.velocityUnits || 0) || item.estimatedDays == null)
    return "暂无销量";
  return `${Number(item.estimatedDays).toFixed(1)} 天`;
}
function applyDateRange(range, preferred = preset.value) {
  if (!range?.[0] || !range[1]) return;
  dates.value = range;
  preset.value = matchDashboardPreset(range, preferred);
  if (range[0] === appliedGlobal.value.dateFrom && range[1] === appliedGlobal.value.dateTo
      && preset.value === appliedPreset.value) return;
  load(true, "dates");
}
function setPreset(value) {
  applyDateRange(presetDates(value), value);
}
function change(key) {
  const previous = Number(data.value?.previous[key] || 0);
  return previous
    ? Number(
        (((data.value.metrics[key] - previous) / previous) * 100).toFixed(1),
      )
    : null;
}
function changeText(key) {
  const value = change(key);
  return value == null
    ? "上期为 0，暂无可比值"
    : `${value > 0 ? "+" : ""}${value}%`;
}
function globalQuery() {
  return {
    dateFrom: dates.value?.[0] || "",
    dateTo: dates.value?.[1] || "",
    country: country.value || "",
    style: [...style.value].sort().join(","),
    statuses: [...statuses.value].sort().join(","),
    ...(auth.isSuperAdmin ? { salespersonId: salespersonId.value || "" } : {}),
  };
}
function queryKey(query) {
  return JSON.stringify(
    Object.entries(query)
      .filter(([, value]) => value != null && value !== "")
      .sort(([a], [b]) => a.localeCompare(b)),
  );
}
const scalar = (value) => (typeof value === "string" ? value : "");
function readRoute() {
  const q = route.query;
  requestedStyleQuery.value = null;
  salespersonId.value = auth.isSuperAdmin ? scalar(q.salespersonId) : "";
  country.value = scalar(q.country);
  style.value = scalar(q.style).split(",").filter(Boolean);
  statuses.value = scalar(q.statuses).split(",").filter(value => value in statusNames);
  const dateFilter = dashboardDateFilter(q);
  dates.value = dateFilter.dates;
  preset.value = dateFilter.preset;
  styleSalespersonId.value = auth.isSuperAdmin ? scalar(q.styleSalespersonId) : "";
  styleKeyword.value = scalar(q.styleKeyword);
  styleCategory.value = scalar(q.styleCategory);
  styleRisk.value = [
    "backordered",
    "out_of_stock",
    "no_sales",
    "critical",
    "warning",
    "healthy",
  ].includes(q.styleRisk)
    ? q.styleRisk
    : "";
  styleSort.value = [
    "units",
    "amount",
    "stock",
    "estimatedDays",
    "lastSoldAt",
  ].includes(q.styleSort)
    ? q.styleSort
    : "units";
  styleDirection.value = q.styleDirection === "asc" ? "asc" : "desc";
  velocityWindow.value = q.velocityWindow === "30" ? "30" : "7";
  stylePage.value =
    Number.isInteger(Number(q.stylePage)) && Number(q.stylePage) > 0
      ? Number(q.stylePage)
      : 1;
  stylePageSize.value = [10, 25, 50].includes(Number(q.stylePageSize))
    ? Number(q.stylePageSize)
    : 10;
  appliedGlobal.value = globalQuery();
}
let syncedRouteKey = "",
  seq = 0,
  styleSeq = 0,
  detailSeq = 0;
let overviewController, styleController, detailController;
function syncRoute(query, panelSalespersonId) {
  const next = {
    ...appliedGlobal.value,
    datePreset: appliedPreset.value,
    styleSalespersonId: panelSalespersonId,
    styleKeyword: query.keyword,
    styleCategory: query.category,
    styleRisk: query.risk,
    styleSort: query.sort,
    styleDirection: query.direction,
    velocityWindow: query.velocityWindow,
    stylePage: String(stylePage.value),
    stylePageSize: String(stylePageSize.value),
  };
  Object.keys(next).forEach((key) => {
    if (next[key] === "" || next[key] == null) delete next[key];
  });
  syncedRouteKey = queryKey(next);
  if (queryKey(route.query) !== syncedRouteKey) router.replace({ query: next });
}
async function loadStylePerformance(resetPage = false, applyDraft = resetPage) {
  if (resetPage) stylePage.value = 1;
  styleDrawerVisible.value = false;
  styleController?.abort();
  const controller = (styleController = new AbortController()),
    id = ++styleSeq;
  const filters =
    applyDraft || !requestedStyleQuery.value
      ? {
          styleSalespersonId: auth.isSuperAdmin ? styleSalespersonId.value : "",
          keyword: styleKeyword.value.trim(),
          category: styleCategory.value,
          risk: styleRisk.value,
          sort: styleSort.value,
          direction: styleDirection.value,
          velocityWindow: velocityWindow.value,
        }
      : requestedStyleQuery.value;
  const query = {
    ...stylePerformanceQuery(appliedGlobal.value, filters, auth.isSuperAdmin),
    page: String(stylePage.value),
    pageSize: String(stylePageSize.value),
  };
  if (applyDraft) {
    styleRisk.value = query.risk;
    styleSort.value = query.sort;
  }
  requestedStyleQuery.value = filters;
  syncRoute(query, filters.styleSalespersonId);
  stylePerformanceLoading.value = true;
  stylePerformanceError.value = "";
  try {
    const result = await api(
      "dashboard?" +
        new URLSearchParams({ view: "style-performance", ...query }),
      { signal: controller.signal },
    );
    if (id !== styleSeq) return;
    stylePerformance.value = result;
    stylePage.value = result.page;
    appliedStyleQuery.value = query;
    syncRoute(query, filters.styleSalespersonId);
  } catch (e) {
    if (id === styleSeq && e.name !== "AbortError") {
      stylePerformanceError.value = errorMessage(e);
      stylePerformance.value = { items: null, summary: {} };
    }
  } finally {
    if (id === styleSeq) stylePerformanceLoading.value = false;
  }
}
async function exportStylePerformance() {
  if (styleExporting.value || stylePerformanceLoading.value || !stylePerformance.value.total || stylePerformanceError.value) return;
  const query = stylePerformanceExportQuery(appliedStyleQuery.value);
  styleExporting.value = true;
  try {
    await downloadStyles(
      "dashboard/style-performance/export?" + new URLSearchParams(query),
      `款号商品表现_${query.dateFrom}_${query.dateTo}.xlsx`,
      { requestTimeout: 60000 },
    );
  } catch (error) {
    notifyError(error);
  } finally {
    styleExporting.value = false;
  }
}
function changeStylePage(page) {
  if (page === stylePage.value) return;
  stylePage.value = page;
  loadStylePerformance(false);
}
function changeStylePageSize(size) {
  stylePageSize.value = size;
  loadStylePerformance(true);
}
function changeVelocityWindow(value) {
  if (requestedStyleQuery.value) {
    requestedStyleQuery.value = { ...requestedStyleQuery.value, velocityWindow: value };
  }
  loadStylePerformance(true, false);
}
async function openStyle(row) {
  if (!row) return;
  detailController?.abort();
  const controller = (detailController = new AbortController()),
    id = ++detailSeq;
  selectedStyle.value = row;
  styleDrawerVisible.value = true;
  styleDetailLoading.value = true;
  styleDetailError.value = "";
  styleDetail.value = null;
  try {
    const result = await api(
      "dashboard?" +
        new URLSearchParams({
          ...appliedStyleQuery.value,
          view: "style-detail",
          styleCode: row.styleCode,
        }),
      { signal: controller.signal },
    );
    if (id === detailSeq) styleDetail.value = result;
  } catch (e) {
    if (id === detailSeq && e.name !== "AbortError")
      styleDetailError.value = errorMessage(e);
  } finally {
    if (id === detailSeq) styleDetailLoading.value = false;
  }
}
async function load(resetPage = false, source = "all") {
  overviewController?.abort();
  const controller = (overviewController = new AbortController()),
    id = ++seq;
  const applyDraft = source === "all";
  const query = applyDraft ? globalQuery() : { ...appliedGlobal.value };
  if (source === "dates") [query.dateFrom, query.dateTo] = dates.value;
  if (queryKey(query) !== queryKey(appliedGlobal.value)) {
    // Keep the lower picker mounted while changing dates; removing the whole
    // dashboard would jump a user working in the lower panel back to the top.
    if (source !== "dates") {
      data.value = null;
      stylePerformance.value = {};
    }
    styleDetail.value = null;
    styleDrawerVisible.value = false;
  }
  if (auth.userRole === "sales" || query.salespersonId) { styleRisk.value = ""; if (["stock","estimatedDays"].includes(styleSort.value)) styleSort.value = "units"; }
  resetPage ||=
    queryKey(query) !== queryKey(appliedGlobal.value) &&
    !!appliedGlobal.value.dateFrom;
  appliedGlobal.value = query;
  if (source !== "applied") appliedPreset.value = preset.value;
  loading.value = true;
  error.value = "";
  const owners = auth.isSuperAdmin && !salespeople.value.length
    ? api("salespeople", { signal: controller.signal }).then(result => {
        if (id === seq) salespeople.value = result.items;
      }).catch(e => { if (id === seq && e.name !== "AbortError") error.value = errorMessage(e); })
    : null;
  const overview = (async () => {
    try {
      const result = await api(
        "dashboard?" + new URLSearchParams({ view: "workbench", ...query }),
        { signal: controller.signal },
      );
      if (id === seq) data.value = result;
    } catch (e) {
      if (id === seq && e.name !== "AbortError") {
        error.value = errorMessage(e);
        data.value = null;
      }
    }
  })();
  await Promise.all([overview, loadStylePerformance(resetPage, applyDraft), owners]);
  if (id === seq) loading.value = false;
}
watch(styleDrawerVisible, (visible) => {
  if (!visible) {
    ++detailSeq;
    detailController?.abort();
  }
});
watch(
  () => route.query,
  (query) => {
    if (route.path !== "/dashboard") return;
    if (queryKey(query) === syncedRouteKey) return;
    readRoute();
    load(false);
  },
);
onMounted(() => {
  readRoute();
  load(false);
});
onBeforeUnmount(() => {
  ++seq;
  ++styleSeq;
  ++detailSeq;
  overviewController?.abort();
  styleController?.abort();
  detailController?.abort();
});
</script>

<style scoped>
.style-performance-panel {
  margin-bottom: 16px;
}
.style-performance-title {
  align-items: flex-start;
}
.style-performance-title small,
.style-name {
  display: block;
  color: var(--muted);
  margin-top: 4px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.style-performance-title small {
  white-space: normal;
}
.filter-scope {
  margin: 12px 0 0;
  line-height: 1.6;
}
.filter-scope span {
  color: var(--accent);
}
.calculation-note {
  margin: 12px 0;
  line-height: 1.8;
}
.style-performance-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding: 12px 0;
  border-top: 1px solid var(--line);
  border-bottom: 1px solid var(--line);
}
.style-performance-filters .el-input {
  width: 270px;
}
.style-performance-filters .el-select {
  width: 150px;
}
.style-performance-filters .sort-direction {
  width: 115px;
}
.style-performance-filters .style-salesperson {
  width: 170px;
}
.style-report-date {
  position: relative; display: flex; max-width: 100%; min-width: 0;
}
.style-report-date :deep(.el-date-editor) { width: 245px; min-width: 0; max-width: 100%; }
.style-report-date :deep(.el-range-input) { min-width: 0; }
.date-sr-only {
  position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
  overflow: hidden; clip-path: inset(50%); white-space: nowrap;
}
.style-summary-grid,
.style-detail-summary {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 10px;
  padding: 14px 0;
}
.style-detail-summary {
  grid-template-columns: repeat(5, minmax(0, 1fr));
}
.style-summary-grid > div,
.style-detail-summary > div {
  padding: 10px 12px;
  background: #f8fafc;
  border: 1px solid var(--line);
  border-radius: 6px;
  min-width: 0;
}
.style-summary-grid span,
.style-detail-summary span {
  display: block;
  color: var(--muted);
  font-size: 12px;
}
.style-summary-grid strong,
.style-detail-summary strong {
  display: block;
  margin-top: 6px;
  font-variant-numeric: tabular-nums;
}
.style-performance-table :deep(.cell),
.style-detail-table :deep(.cell) {
  min-width: 0;
}
.style-link {
  display: block;
  max-width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--accent);
  cursor: pointer;
  font: inherit;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.style-performance-footer {
  flex-wrap: wrap;
  gap: 10px;
}
.style-detail-links {
  margin-top: 18px;
}
.size-detail {
  padding: 12px 18px;
  background: #f8fafc;
}
.size-detail h3 {
  margin: 0 0 12px;
  font-size: 13px;
}
.country-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 0 28px;
}
.country-grid .ranking-row {
  margin: 8px 0;
}
.snapshot-grid {
  grid-template-columns: repeat(7, minmax(0, 1fr));
}
.snapshot-grid > div {
  padding: 12px 8px;
}
@media (max-width: 767px) {
  .style-performance-filters > .el-button[type="submit"] { transition-property: background-color, border-color, color, box-shadow; }
  .style-performance-filters.is-expanded > .style-report-date { order: 3; flex: 1 0 100%; }
  .style-performance-filters.is-expanded > .el-button[type="submit"] { order: 5; align-self: flex-end; }
  .style-performance-panel .style-performance-title { flex-direction:row; align-items:center; gap:12px; }
  .style-performance-title .style-export-button { margin-left:0; }
  .mobile-dashboard-range > div { min-width:0; }
  .mobile-dashboard-range > div > button { min-width:0; min-height:44px; }
  .mobile-dashboard-range > .mobile-dashboard-filter { flex:0 0 44px; width:44px; min-width:44px; height:44px; min-height:44px; }
  .mobile-dashboard-inline-filters { min-width:0; margin:0 0 20px; padding:16px; border:1px solid #e6edf6; border-radius:16px; background:#fff; }
  .mobile-dashboard-inline-filters :deep(.el-form-item) { min-width:0; }
  .mobile-dashboard-inline-filters :deep(.el-form-item__label) { font-size:12px; color:#64748b; }
  .mobile-dashboard-inline-filters :deep(.el-form-item__content) { min-width:0; }
  .mobile-dashboard-inline-filters :deep(.el-select), .mobile-dashboard-inline-filters :deep(.el-date-editor) { width:100%!important; min-width:0; max-width:100%; box-sizing:border-box; }
  .mobile-dashboard-inline-filters :deep(.el-range-input) { min-width:0; }
  .mobile-dashboard-filter-actions { display:flex; justify-content:flex-end; gap:8px; }
  .mobile-dashboard-filter-actions :deep(.el-button) { min-height:44px; margin:0; }
}
@media (max-width: 1023px) {
  .style-performance-title {
    flex-direction: column;
  }
  .style-summary-grid,
  .style-detail-summary,
  .snapshot-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 639px) {
  .style-performance-filters .el-input,
  .style-performance-filters .el-select {
    width: 100%;
  }
  .style-summary-grid,
  .style-detail-summary,
  .snapshot-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .style-performance-footer {
    align-items: flex-start;
    flex-direction: column;
  }
}
.style-summary-grid > .temporary, .snapshot-grid > .temporary, .style-detail-summary > .temporary,
:deep(td.temp-cell.el-table__cell) { background-color: #fffbeb; }
:deep(th.temp-cell.el-table__cell) { background-color: #fef3c7; }
.temporary > span, :deep(th.temp-cell.el-table__cell) {
  color: #906000;
  font-weight: 600;
}
</style>
